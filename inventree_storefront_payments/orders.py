"""Orders from the public shop: placed without signing in, held for a while, and paid at the gateway.

An order takes its stock by allocating it, so InvenTree, the till and the staff's app see it as
taken. When nobody pays in time the order is cancelled, which frees the stock; the gateway is asked
first, because a payment may be under way.

A payment is recorded by the storefront, as any other. For that its attempt is written on the order
in the storefront's own format, before the gateway is asked for it.
"""

import contextlib
import datetime
import hmac
import logging
import math
import re
from decimal import ROUND_HALF_UP, Decimal

from django.core.cache import cache
from django.db import IntegrityError, transaction

from . import catalogue, store
from .remote import Failed, Gateway
from .reports import REPORT, later

logger = logging.getLogger('inventree')

# On the order's metadata. The first is this plugin's; the others are the storefront's.
MARK = 'storefront_shop'
ATTEMPTS = 'depot_ledger_mobile_money'
PAYMENTS = 'depot_ledger_payment'

CUSTOMER = 'Online customer'
MAX_LINES = 50
MAX_QUANTITY = 9999
# Payment pages for one order: each holds its stock for the whole time again.
MAX_PAGES = 3
# A page that was asked for may still be on its way for this long.
LOST_SECONDS = 120
# How long a payment can still turn out well after its page ran out, as the gateway does.
LATE_SECONDS = 48 * 3600
# How long the gateway's word on a payment is kept: buyers' pages ask often.
ASKED_SECONDS = 4
FORGET_DAYS = 30
RELEASE = 'inventree_storefront_payments.orders.release'
FORGET = 'inventree_storefront_payments.orders.forget'


class Refused(Exception):
    """The order can't be placed or paid. `answer` is for the buyer."""

    def __init__(self, status, **answer):
        super().__init__(answer.get('detail', ''))
        self.status = status
        self.answer = answer


# What it costs


def quote(items, delivery):
    """What these items cost now, from fresh prices and stock. `items`: [(product id, quantity)]."""
    products = {product['id']: product for product in catalogue.fresh([product_id for product_id, _ in items])}
    lines, total = [], Decimal(0)
    for product_id, quantity in items:
        product = products.get(product_id)
        if product is None:
            lines.append({'product': product_id, 'quantity': quantity, 'problem': 'GONE'})
            continue
        each = catalogue.price_for(product, quantity)
        amount = (each * quantity).quantize(Decimal('0.01'), ROUND_HALF_UP)
        total += amount
        line = {'product': product_id, 'name': product['name'], 'quantity': quantity, 'price': each, 'amount': amount}
        if product['free'] is not None and product['free'] < quantity:
            line.update(problem='SHORT', left=product['free'])
        lines.append(line)
    fee = Decimal(delivery['fee'])
    return {
        'currency': catalogue.currency(),
        'lines': lines,
        'delivery': fee,
        # The gateway takes whole amounts.
        'total': Decimal(math.ceil(total + fee)),
        'ok': not any('problem' in line for line in lines),
    }


# Placing one


def place(order):
    """(order, its token) for checked details. The same checkout id gives the same order."""
    for tries_left in (2, 1, 0):
        try:
            return _place(order)
        except IntegrityError:
            # Someone at InvenTree made an order in the same instant, and has its number.
            if not tries_left:
                raise


def _place(details):
    from order.models import SalesOrder, SalesOrderExtraLine, SalesOrderLineItem
    from stock.models import StockItem

    checkout = _digest('checkout', details['checkout'])
    # One order at a time: InvenTree gives two orders made at once the same number.
    with store.exclusive():
        customer = _customer()
        found = SalesOrder.objects.filter(customer=customer, **{f'metadata__{MARK}__checkout': checkout}).first()
        if found:
            return found, _token(found.pk, checkout)
        visitor, phone = _digest('visitor', details['visitor']), _digest('phone', details['phone'])
        _check_limits(customer, visitor, phone)
        # Nobody may take these until the order has them.
        ids = [product_id for product_id, _ in details['items']]
        list(StockItem.objects.select_for_update().filter(part__in=ids).order_by('pk').values_list('pk', flat=True))
        priced = quote(details['items'], details['delivery'])
        if not priced['ok'] or priced['total'] != details['total']:
            raise Refused(409, detail='Prices or stock have changed.', quote=priced)

        contact, address = _buyer(customer, details)
        order = SalesOrder.objects.create(
            customer=customer,
            contact=contact,
            address=address,
            description=f'Online order · {details["delivery"]["name"]}'[:250],
            order_currency=priced['currency'],
        )
        for line in priced['lines']:
            row = SalesOrderLineItem(
                order=order, part_id=line['product'], quantity=line['quantity'],
                sale_price=line['price'], sale_price_currency=priced['currency'],
            )
            row.save(update_order=False)
            _allocate(row)
        if priced['delivery']:
            SalesOrderExtraLine(
                order=order, reference='Shipping', description=f'Delivery: {details["delivery"]["name"]}'[:250],
                quantity=1, price=priced['delivery'], price_currency=priced['currency'],
            ).save(update_order=False)
        order.metadata = {
            **(order.metadata or {}),
            MARK: {
                'checkout': checkout, 'visitor': visitor, 'phone': phone, 'pages': [], 'until': _iso(_hold()),
                'placedAt': _iso(_now()), 'delivery': details['delivery']['name'],
                'pickup': details['delivery']['area'] is None,
            },
        }
        # Works out the total, which the payment is for.
        order.save()
        _new_page(order)
        order.save()
        order.issue_order()
        # In the same transaction, so an order never holds stock without its release being planned.
        later(RELEASE, store.checkout()['holdMinutes'] * 60 + 60, order.pk)
        return order, _token(order.pk, checkout)


def _allocate(line):
    """Takes the line's stock, oldest first. The caller holds the stock's lock, and has seen that it is enough."""
    from order.models import SalesOrderAllocation
    from part.models import Part

    if line.part.virtual:
        return
    needed = Decimal(line.quantity)
    for item in catalogue.sellable(Part.objects.filter(pk=line.part_id)).order_by('pk'):
        taken = min(needed, item.unallocated_quantity())
        if taken > 0:
            SalesOrderAllocation.objects.create(line=line, item=item, quantity=taken)
            needed -= taken
        if needed <= 0:
            return
    raise Refused(409, detail='Prices or stock have changed.')


def _check_limits(customer, visitor, phone):
    limits = store.checkout()
    mine = theirs = everyone = 0
    now = _now()
    for order in _unpaid(customer):
        mark = order.metadata[MARK]
        everyone += 1
        mine += mark.get('visitor') == visitor
        theirs += mark.get('phone') == phone
        # Its release should have run long ago: the plan for it was lost.
        if _time(mark.get('until')) < now - datetime.timedelta(minutes=90) and cache.add(f'{MARK}:{order.pk}', 1, 3600):
            later(RELEASE, 0, order.pk)
    if mine >= limits['perVisitor'] or theirs >= limits['perPhone']:
        raise Refused(429, detail='You have orders that are not paid yet. Pay for one of them, or wait until they run out.')
    if everyone >= limits['perShop']:
        logger.error('Storefront payments: the shop takes no orders, because %s are unpaid', everyone)
        raise Refused(429, detail='The shop is very busy. Try again in a few minutes.')


def _unpaid(customer):
    """The shop's orders that hold stock without a payment."""
    from order.models import SalesOrder
    from order.status_codes import SalesOrderStatusGroups

    orders = SalesOrder.objects.filter(customer=customer, status__in=SalesOrderStatusGroups.OPEN)
    return [order for order in orders.only('pk', 'metadata') if MARK in (order.metadata or {}) and not _paid(order)]


def _customer():
    """The one customer of all online orders. A company per buyer would fill the business's list with strangers."""
    from company.models import Address, Company

    found = Company.objects.filter(pk=store.checkout()['customer'] or 0).first()
    if found is None:
        found = Company.objects.filter(name=CUSTOMER, is_customer=True).first() or Company.objects.create(
            name=CUSTOMER, description='Everyone who buys in the online shop', is_customer=True, is_supplier=False,
            is_manufacturer=False, currency=catalogue.currency(),
        )
        store.save_checkout({'customer': found.pk})
    # InvenTree shows a customer's main address on orders without one. It must never be another buyer's.
    if not Address.objects.filter(company=found, primary=True).exists():
        Address.objects.create(company=found, title='Pickup', line1='Collected at the shop', primary=True)
    return found


def _buyer(customer, details):
    """The order's own contact and address. Pickup has the customer's main address, which says so."""
    from company.models import Address, Contact

    delivery = details['delivery']
    with _unlogged():
        contact = Contact.objects.create(
            company=customer, name=details['name'], phone=details['phone'], email=details['email'], role='Online buyer'
        )
        if delivery['area'] is None:
            return contact, Address.objects.filter(company=customer, primary=True).first()
        address = Address.objects.create(
            company=customer, title=details['name'], line1=delivery['line1'], line2=delivery['line2'],
            postal_city=delivery['name'], phone=details['phone'], shipping_notes=delivery['note'],
        )
    return contact, address


def _unlogged():
    """Keeps buyers' details out of InvenTree's history of changes, where they could never be deleted."""
    try:
        from auditlog.context import disable_auditlog
    except ImportError:
        return contextlib.nullcontext()
    return disable_auditlog()


# Paying


def pay(order_id):
    """The address of the page where the order can be paid now.

    Raises Refused when it can't be, and Failed when the gateway doesn't answer: ask again then.
    """
    from order.models import SalesOrder

    connection, gateway = _gateway()
    order = SalesOrder.objects.get(pk=order_id)
    attempt = _latest(order)
    if attempt and attempt['id'] and _payable(order):
        session = _session(gateway, attempt['reference'])
        status = (session or {}).get('status')
        if status == 'PAID':
            _report(attempt)
            raise Refused(409, detail='This order is paid.')
        if status == 'PENDING' or (status == 'OPEN' and session.get('attemptsRemaining') != 0):
            return session['url']
        over = attempt['reference']
    else:
        over = None
    with transaction.atomic():
        order = SalesOrder.objects.select_for_update().get(pk=order_id)
        if not _payable(order):
            raise Refused(409, detail='This order can no longer be paid here.')
        attempt = _latest(order)
        # Unless someone else has just asked for the next one.
        if attempt is None or attempt['reference'] == over:
            if len(order.metadata[MARK]['pages']) >= MAX_PAGES:
                raise Refused(409, detail='This order was tried too many times. It runs out soon: then order again.')
            attempt = _new_page(order)
            order.metadata[MARK]['until'] = _iso(_hold())
            _save(order)
    return _open(connection, gateway, order, attempt)


def _new_page(order):
    """Writes the next attempt on the order, for the caller to save. The storefront finds the payment by it."""
    _, connection, _ = store.state()
    attempts = _attempts(order)
    attempt = {
        'reference': f'{order.reference}-WEB{len(attempts) + 1}',
        'id': '',
        'amount': _amount(order),
        'currency': order.currency,
        'network': '',
        'phone': '',
        'qr': {'url': '', 'expiresAt': '', 'stage': 'scan', 'last': '', 'online': True},
        'status': 'PENDING',
        'reason': '',
        'transaction': '',
        'requestedAt': _iso(_now()),
        'requestedBy': 'online shop',
        'completedAt': None,
        'recorded': False,
        'test': (connection or {}).get('environment') != 'LIVE',
        'account': 'inventree',
    }
    attempts.append(attempt)
    order.metadata[ATTEMPTS] = {**(order.metadata.get(ATTEMPTS) or {}), 'attempts': attempts}
    order.metadata[MARK]['pages'].append(attempt['reference'])
    return attempt


def _open(connection, gateway, order, attempt):
    """Asks the gateway for the attempt's page. Asked again, it answers with the same one."""
    settings = store.checkout()
    status, session = gateway.pass_on(
        'POST',
        '/api/v1/checkout-sessions',
        json={
            'amount': attempt['amount'],
            'currency': attempt['currency'],
            'merchantReference': attempt['reference'],
            'description': f'Order {order.reference}',
            'returnUrl': f'{settings["address"]}/orders/{_token(order.pk, order.metadata[MARK]["checkout"])}',
            'expiresInSeconds': settings['holdMinutes'] * 60,
        },
        headers={'Idempotency-Key': attempt['reference']},
    )
    if session.get('code') in ('IDEMPOTENCY_CONFLICT', 'DUPLICATE_REFERENCE'):
        # It was made before the shop's settings changed.
        status, session = 200, _session(gateway, attempt['reference']) or {}
    if status in (200, 201) and session.get('id') and session.get('url'):
        _change_attempt(order.pk, attempt['reference'], id=session['id'], qr={
            **attempt['qr'], 'url': session['url'], 'expiresAt': session.get('expiresAt') or '',
            'methods': session.get('paymentMethods') or [],
        })
        return session['url']
    if status in (200, 201, 429) or status >= 500:
        raise Failed(f'The gateway gave no payment page ({status}).', status)
    # Nothing to wait for: this can't be paid.
    code = session.get('code')
    logger.error('Storefront payments: the gateway refused a payment page for %s: %s %s', attempt['reference'], status, code)
    reason = (
        "This amount can't be paid online. Contact the shop."
        if code == 'AMOUNT_LIMIT_EXCEEDED'
        else "The shop can't take payments right now. Contact the shop."
    )
    _change_attempt(order.pk, attempt['reference'], status='FAILED', reason=reason, completedAt=_iso(_now()))
    _cancel(order.pk)
    raise Refused(422, detail=reason)


# Letting go


def release(order_id, failures=0):
    """Cancels an order nobody paid, which frees its stock. Run by InvenTree's background worker.

    It asks the gateway first, and plans its own next look for as long as there is something to wait for.
    """
    from order.models import SalesOrder

    order = SalesOrder.objects.filter(pk=order_id).first()
    if order is None or not _held(order):
        return
    try:
        _, gateway = _gateway()
        standings = [(attempt, _standing(gateway, attempt)) for attempt in _attempts(order)]
    except (Failed, Refused) as problem:
        # Without an answer it may be paid. Never given up: the stock would be held for good.
        logger.warning('Storefront payments: %s stays on hold. %s', order.reference, problem)
        return later(RELEASE, min(300 * 2**failures, 3600), order_id, min(failures + 1, 10))
    for attempt, standing in standings:
        if standing == 'PAID':
            return _report(attempt)
    left = (_time(order.metadata[MARK]['until']) - _now()).total_seconds()
    if left > 0 or any(standing == 'WAITING' for _, standing in standings):
        return later(RELEASE, max(int(left) + 60, 300), order_id)
    if _cancel(order_id, len(standings)):
        logger.info('Storefront payments: %s was not paid in time and is cancelled', order.reference)


def _cancel(order_id, asked=None):
    """`asked`: how many attempts the gateway was asked about. A newer one means that the buyer is paying after all."""
    from order.models import SalesOrder

    with transaction.atomic():
        order = SalesOrder.objects.select_for_update().get(pk=order_id)
        if not _held(order) or asked not in (None, len(_attempts(order))):
            return False
        order.cancel_order()
        later(FORGET, FORGET_DAYS * 24 * 3600, order_id)
        return True


def forget(order_id):
    """Deletes the buyer's details from an order that came to nothing."""
    from order.models import SalesOrder
    from order.status_codes import SalesOrderStatus

    order = SalesOrder.objects.filter(pk=order_id).first()
    # With a payment, the shop needs them to give the money back.
    if order is None or order.status != SalesOrderStatus.CANCELLED.value or MARK not in (order.metadata or {}) or _paid(order):
        return
    with transaction.atomic(), _unlogged():
        for details in (order.contact, order.address):
            if details is None or getattr(details, 'primary', False):
                continue
            if not SalesOrder.objects.filter(**{type(details).__name__.lower(): details}).exclude(pk=order.pk).exists():
                details.delete()


def _standing(gateway, attempt):
    """PAID, WAITING or OVER, for an attempt of the shop's or one that staff made."""
    if attempt.get('qr'):
        session = _session(gateway, attempt['reference'])
        if session:
            return {'PAID': 'PAID', 'OPEN': 'WAITING', 'PENDING': 'WAITING'}.get(session.get('status'), 'OVER')
    else:
        payment = _found(gateway, 'payments', attempt['reference'])
        if payment:
            return {'SUCCESSFUL': 'PAID', 'CREATED': 'WAITING', 'PENDING': 'WAITING'}.get(payment.get('status'), 'OVER')
    # The gateway doesn't know it. It may be on its way there.
    asked = _time(attempt.get('requestedAt'))
    return 'WAITING' if _now() - asked < datetime.timedelta(seconds=LOST_SECONDS) else 'OVER'


# The buyer's view


def find(token):
    """The order a buyer's link is for, or None. Its number alone shows nothing."""
    from order.models import SalesOrder

    match = re.fullmatch(r'([1-9][0-9]{0,9})-[0-9a-f]{32}', token)
    order = SalesOrder.objects.filter(pk=int(match.group(1))).first() if match else None
    mark = (order.metadata or {}).get(MARK) if order else None
    return order if mark and hmac.compare_digest(_token(order.pk, mark['checkout']), token) else None


def show(order):
    """The order for its buyer. Nothing personal: the link may be passed on."""
    attempt = _latest(order)
    lines = [
        {
            'product': line.part_id,
            'name': line.part.name if line.part else 'Product',
            'quantity': line.quantity,
            'price': line.sale_price.amount if line.sale_price else Decimal(0),
            'amount': (line.total_line_price.amount if line.total_line_price else Decimal(0)).quantize(Decimal('0.01')),
        }
        for line in order.lines.select_related('part').order_by('pk')
    ]
    extra = [line.total_line_price.amount for line in order.extra_lines.all() if line.total_line_price]
    mark = order.metadata[MARK]
    return {
        'reference': order.reference,
        'state': _state(order, attempt),
        'currency': order.currency,
        'lines': lines,
        'delivery': {'name': mark['delivery'], 'fee': sum(extra, Decimal(0))},
        'pickup': {'place': store.checkout()['pickupPlace']} if mark['pickup'] else None,
        'total': Decimal(_amount(order)),
        'payUntil': mark['until'],
        'placedAt': mark['placedAt'],
        'shipments': [] if mark['pickup'] else [
            {
                'sentAt': shipment.shipment_date.isoformat(),
                'deliveredAt': shipment.delivery_date.isoformat() if shipment.delivery_date else None,
                'tracking': shipment.tracking_number,
                'link': web_link(shipment.link),
            }
            for shipment in sent_shipments(order)
        ],
    }


def sent_shipments(order):
    """What has left, oldest first."""
    return list(order.shipments.filter(shipment_date__isnull=False).order_by('shipment_date', 'pk'))


def all_sent(order):
    """Whether nothing is left to send. From the shipments: InvenTree brings the lines up to date later."""
    from order.status_codes import SalesOrderStatus

    if order.status in (SalesOrderStatus.SHIPPED.value, SalesOrderStatus.COMPLETE.value):
        return True
    return all(
        sum(allocation.quantity for allocation in line.allocations.all() if allocation.shipment and allocation.shipment.shipment_date)
        >= line.quantity
        for line in order.lines.select_related('part').prefetch_related('allocations__shipment')
        if not (line.part and line.part.virtual)
    )


def web_link(link):
    """Staff can type anything as a shipment's link."""
    return link if re.match(r'https?://', link or '') else ''


def _progress(order):
    """How far a paid order has got: PREPARING, PART_SENT, SENT, DELIVERED, or None before any of it."""
    sent = sent_shipments(order)
    if not sent:
        return 'PREPARING' if order.allocations().filter(shipment__isnull=False).exists() else None
    if not all_sent(order):
        return 'PART_SENT'
    return 'DELIVERED' if all(shipment.delivery_date for shipment in sent) else 'SENT'


def _state(order, attempt):
    """How it stands: UNPAID, PAYING, PART_PAID, PAID or how far it got since, CANCELLED, REFUND, or UNKNOWN.

    UNKNOWN is while the gateway doesn't answer.
    """
    from order.status_codes import SalesOrderStatus

    if order.status in (SalesOrderStatus.SHIPPED.value, SalesOrderStatus.COMPLETE.value):
        # Staff can finish an order without a shipment.
        return 'DELIVERED' if _progress(order) == 'DELIVERED' else 'SENT'
    cancelled = order.status == SalesOrderStatus.CANCELLED.value
    received = _received(order)
    if received:
        return 'REFUND' if cancelled else (_progress(order) or 'PAID') if received >= _amount(order) else 'PART_PAID'
    asked = _time((attempt or {}).get('requestedAt'))
    late = _now() - asked > datetime.timedelta(seconds=LATE_SECONDS)
    if attempt is None or (cancelled and (late or attempt['status'] == 'FAILED')):
        return 'CANCELLED' if cancelled else 'UNPAID'
    try:
        _, gateway = _gateway()
        status = _kept_status(gateway, attempt['reference'])
    except (Failed, Refused):
        return 'CANCELLED' if cancelled else 'UNKNOWN'
    if status == 'PAID':
        # Recorded by now, unless its report was lost.
        _report(attempt)
        return 'REFUND' if cancelled else 'PAID'
    return 'CANCELLED' if cancelled else 'PAYING' if status == 'PENDING' else 'UNPAID'


def _kept_status(gateway, reference):
    key = f'{MARK}:status:{reference}'
    status = cache.get(key)
    if status is None:
        status = (_session(gateway, reference) or {}).get('status') or 'NONE'
        cache.set(key, status, ASKED_SECONDS)
    return status


# Small parts


def ready():
    """Whether orders can be placed: the reasons why not, for the people who run the shop."""
    settings, missing = store.checkout(), []
    if not store.shop()['enabled']:
        missing.append('OFF')
    if store.state()[0] != store.CONNECTED:
        missing.append('NOT_CONNECTED')
    if not settings['address']:
        missing.append('NO_ADDRESS')
    if not settings['keyHash']:
        missing.append('NO_KEY')
    if not settings['pickup'] and not store.areas():
        missing.append('NO_DELIVERY')
    return missing


def _gateway():
    state, connection, _ = store.state()
    if state != store.CONNECTED:
        raise Refused(503, detail="The shop can't take payments right now.")
    return connection, Gateway(connection['gatewayUrl'], connection['apiKey'])


def _found(gateway, what, reference):
    """What the gateway has under this reference, or None. Raises Failed without a clear answer."""
    status, body = gateway.pass_on('GET', f'/api/v1/{what}', params={'merchantReference': reference})
    if status == 404 and body.get('code'):
        return None
    if status != 200:
        raise Failed(f'The gateway answered with an error ({status}).', status)
    return body


def _session(gateway, reference):
    return _found(gateway, 'checkout-sessions', reference)


def _report(attempt):
    """Has the storefront record the payment, as after a report of the gateway. At most once a minute."""
    from InvenTree.tasks import offload_task

    if cache.add(f'{MARK}:report:{attempt["reference"]}', 1, 60):
        offload_task(
            REPORT, attempt['reference'], attempt['id'] or None, '', group='storefront-payments', force_async=True
        )


def _change_attempt(order_id, reference, **changed):
    from order.models import SalesOrder

    with transaction.atomic():
        order = SalesOrder.objects.select_for_update().get(pk=order_id)
        for attempt in _attempts(order):
            # The storefront may have found it paid meanwhile.
            if attempt['reference'] == reference and attempt['status'] == 'PENDING':
                attempt.update(changed)
                _save(order)


def _save(order):
    """Only the metadata, so nothing else that changed meanwhile is undone."""
    type(order).objects.filter(pk=order.pk).update(metadata=order.metadata)


def _attempts(order):
    """The payment attempts on an order: the list itself, so changes to it can be saved."""
    found = ((order.metadata or {}).get(ATTEMPTS) or {}).get('attempts')
    return found if isinstance(found, list) else []


def _latest(order):
    """The newest payment page the shop asked for."""
    pages = order.metadata[MARK]['pages']
    return next((attempt for attempt in _attempts(order) if pages and attempt['reference'] == pages[-1]), None)


def _received(order):
    entries = ((order.metadata or {}).get(PAYMENTS) or {}).get('entries')
    return sum(Decimal(str(entry.get('amount') or 0)) for entry in entries) if isinstance(entries, list) else Decimal(0)


def _paid(order):
    return _received(order) > 0


def _payable(order):
    from order.status_codes import SalesOrderStatusGroups

    return order.status in SalesOrderStatusGroups.OPEN and not _paid(order)


def _held(order):
    """Whether the shop may still take the order back: not paid, and staff haven't begun to send it."""
    return (
        MARK in (order.metadata or {})
        and _payable(order)
        and not order.completed_shipments().exists()
        and not order.allocations().filter(shipment__isnull=False).exists()
    )


def _amount(order):
    return math.ceil(order.total_price.amount if order.total_price else 0)


def _hold():
    return _now() + datetime.timedelta(minutes=store.checkout()['holdMinutes'])


def _digest(kind, value):
    return store.keyed(f'shop-{kind}', value)


def _token(order_id, checkout):
    """The secret in the buyer's link. Worked out again each time, so the database alone doesn't tell it."""
    return f'{order_id}-{store.keyed("shop-order", f"{order_id}:{checkout}")[:32]}'


def token_of(order):
    """The secret in the link to an order that was bought in the shop."""
    return _token(order.pk, order.metadata[MARK]['checkout'])


def _iso(moment):
    """As the storefront writes times."""
    return moment.astimezone(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _now():
    """Always with its time zone, which InvenTree can be set to leave out."""
    return datetime.datetime.now(datetime.timezone.utc)


def _time(value):
    try:
        return datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
