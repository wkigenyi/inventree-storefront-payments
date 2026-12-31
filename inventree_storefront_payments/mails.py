"""Emails to buyers, sent with InvenTree's own mail settings: paid, sent, and cancelled after it was paid.

Nothing is sent for an order that isn't paid. Anyone can type anyone's address in the shop, so that
would let strangers send mail in the shop's name.

InvenTree saves an order when a payment is recorded on it, and a shipment when it is sent. Each save
has a worker look at what the buyer wasn't told yet. That is kept on the order's contact, which
nothing else writes to: staff's apps write to the order at the same moment.
"""

import logging

from django.db import transaction
from django.db.models.signals import post_save

from . import orders, store

logger = logging.getLogger('inventree')

TELL = 'inventree_storefront_payments.mails.tell'


def watch():
    """Looks at every order and shipment that is saved. Harmless when InvenTree loads the plugin again."""
    post_save.connect(_order_saved, sender='order.SalesOrder', weak=False, dispatch_uid=f'{TELL}:order')
    post_save.connect(_shipment_saved, sender='order.SalesOrderShipment', weak=False, dispatch_uid=f'{TELL}:shipment')


def _order_saved(sender, instance, raw=False, **kwargs):
    # Staff's work must not fail here, whatever is in the metadata.
    try:
        if not raw and _ours(instance) and orders._paid(instance):
            _plan(instance.pk)
    except Exception:
        logger.exception('Storefront payments: the payments of order %s could not be read', instance.pk)


def _shipment_saved(sender, instance, raw=False, **kwargs):
    if not raw and instance.shipment_date and _ours(instance.order):
        _plan(instance.order_id)


def _ours(order):
    # Metadata can be anything: InvenTree's API lets staff write it.
    return isinstance(order.metadata, dict) and isinstance(order.metadata.get(orders.MARK), dict) and order.contact_id


def _plan(order_id):
    def plan():
        from InvenTree.tasks import offload_task

        # Nor must it when a mail can't be planned.
        try:
            offload_task(TELL, order_id, group='storefront-payments', force_async=True)
        except Exception:
            logger.exception('Storefront payments: no email could be planned for order %s', order_id)

    transaction.on_commit(plan)


def configured():
    """Whether InvenTree can send mail."""
    from InvenTree.helpers_email import is_email_configured

    return is_email_configured()


def sending():
    """Whether buyers get emails."""
    return bool(store.checkout()['emails'] and configured())


def tell(order_id):
    """Sends the buyer what is new about their order. Run by InvenTree's background worker."""
    from company.models import Contact
    from InvenTree.helpers_email import send_email
    from order.models import SalesOrder

    order = SalesOrder.objects.filter(pk=order_id).first()
    if order is None or not _ours(order) or not store.active():
        return
    with transaction.atomic():
        contact = Contact.objects.select_for_update().filter(pk=order.contact_id).first()
        if contact is None or not contact.email:
            return
        known = (contact.metadata or {}).get(orders.MARK)
        told = known if isinstance(known, list) else []
        new = [(what, subject, body) for what, subject, body in _due(order, contact.name) if what not in told]
        if not new:
            return
        # Also while no mail can be sent: old news isn't sent later. Not `save`, which writes InvenTree's history.
        metadata = {**(contact.metadata or {}), orders.MARK: [*told, *(what for what, _, _ in new)]}
        Contact.objects.filter(pk=contact.pk).update(metadata=metadata)
        if not sending():
            return
        reply = store.shop()['email']
        for what, subject, body in new:
            sent, why = send_email(
                subject, body, [contact.email], headers={'Reply-To': reply} if reply else None, force_async=True
            )
            if not sent:
                logger.warning('Storefront payments: %s: no email %s. %s', order.reference, what, why)


def _due(order, name):
    """What the buyer should know by now: [(what, subject, text)]."""
    from order.status_codes import SalesOrderStatus

    from .shop import shop_name

    shop = ' '.join(shop_name(store.shop()).split())
    pickup = order.metadata[orders.MARK].get('pickup')
    received = orders._received(order)

    def mail(what, news, *text):
        return what, f'{shop}: order {order.reference} {news}', _letter(order, name, shop, text)

    if order.status == SalesOrderStatus.CANCELLED.value:
        return [mail('CANCELLED', 'was cancelled', (
            f'Your order {order.reference} was cancelled. You paid {_money(received, order.currency)} for it, '
            'which we owe back to you. If you have not heard from us, contact us.'
        ))] if received else []
    due = []
    if received and received >= orders._amount(order):
        place = store.checkout()['pickupPlace']
        due.append(mail(
            'PAID', 'is paid',
            f'Thank you. We have your payment of {_money(received, order.currency)} for order {order.reference}.',
            _lines(order),
            f'Collect it {f"at {place}" if place else "at the shop"}. Bring your order number.' if pickup
            else 'We will write again when it is on its way.',
        ))
    # Whoever collects it was there.
    for shipment in [] if pickup else orders.sent_shipments(order):
        what = 'Your order' if orders.all_sent(order) else 'Part of your order'
        due.append(mail(
            f'SENT {shipment.pk}', 'is on its way', f'{what} {order.reference} was sent.',
            '\n'.join(filter(None, (
                shipment.tracking_number and f'Tracking number: {shipment.tracking_number}', orders.web_link(shipment.link)
            ))),
        ))
    return due


def _letter(order, name, shop, text):
    settings, seller = store.checkout(), store.shop()
    link = f'{settings["address"]}/orders/{orders.token_of(order)}' if settings['address'] and seller['enabled'] else ''
    connection = store.state()[1]
    return '\n\n'.join(filter(None, (
        f'Hello {" ".join(name.split())},',
        'THIS IS A TEST: no real money was paid, and nothing will be sent.'
        if connection and connection['environment'] != 'LIVE' else '',
        *text,
        link and f'Your order: {link}',
        '\n'.join(filter(None, (shop, seller['phone'], seller['email']))),
    )))


def _lines(order):
    rows = [f'{line.quantity.normalize():f} x {line.part.name}' for line in order.lines.select_related('part').order_by('pk') if line.part]
    return '\n'.join(rows)


def _money(amount, currency):
    return f'{currency} {amount:,.0f}' if amount == int(amount) else f'{currency} {amount:,.2f}'
