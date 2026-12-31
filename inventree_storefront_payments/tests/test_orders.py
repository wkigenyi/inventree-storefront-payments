"""Buying in the public shop. Run inside InvenTree: see README.md, Development."""

import ast
import datetime
import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from django_q.models import Schedule

from common.settings import set_global_setting
from company.models import Address, Contact
from InvenTree.unit_test import InvenTreeAPITestCase
from order.models import SalesOrder, SalesOrderShipment
from order.status_codes import SalesOrderStatus
from part.models import Part
from plugin.registry import registry
from stock.models import StockItem

from inventree_storefront_payments import orders, remote, store
from inventree_storefront_payments.plugin import SLUG

BASE = f'/plugin/{SLUG}/shop/'
SITE = 'https://buy.example.com'
VISITOR = '41.210.1.2'


class Gateway:
    """The payment gateway's checkout sessions, as its API answers."""

    def __init__(self):
        self.sessions = {}
        self.payments = {}
        self.asked = []
        self.down = False
        self.refuse = None

    def __call__(self, method, url, headers=None, json=None, params=None, **kwargs):
        assert headers['Authorization'] == 'Bearer mk_test_abcdefgh1234' and kwargs['allow_redirects'] is False
        if self.down:
            raise remote.requests.exceptions.ConnectionError
        path = url.removeprefix('https://pay.example.com/api/v1/')
        if method == 'GET':
            found = {'checkout-sessions': self.sessions, 'payments': self.payments}[path].get(params['merchantReference'])
            return self.answer(200, found) if found else self.answer(404, {'code': 'NOT_FOUND'})
        assert (method, path) == ('POST', 'checkout-sessions')
        self.asked.append(json)
        if self.refuse:
            return self.answer(*self.refuse)
        reference = json['merchantReference']
        assert headers['Idempotency-Key'] == reference
        found = self.sessions.setdefault(reference, {
            'id': f'session-{reference}', 'status': 'OPEN', 'url': f'https://pay.example.com/c/{reference}',
            'expiresAt': '2027-01-01T00:00:00Z', 'attemptsRemaining': 5, 'paymentMethods': ['MOBILE_MONEY'], 'sent': json,
        })
        if found['sent'] != json:
            return self.answer(409, {'code': 'IDEMPOTENCY_CONFLICT'})
        return self.answer(201, found)

    @staticmethod
    def answer(status, body):
        response = mock.Mock(status_code=status)
        response.json.return_value = body
        return response


class ShopTestCase(InvenTreeAPITestCase):
    """A shop that takes orders, and a buyer."""

    superuser = True

    @classmethod
    def setUpTestData(cls):
        """Once for all: InvenTree loads every plugin again each time one is switched on."""
        super().setUpTestData()
        set_global_setting('ENABLE_PLUGINS_URL', True)
        registry.set_plugin_state(SLUG, True)

    def setUp(self):
        super().setUp()
        set_global_setting('CURRENCY_CODES', 'UGX,USD,KES')
        set_global_setting('INVENTREE_DEFAULT_CURRENCY', 'UGX')
        cache.clear()
        with store.exclusive():
            store._write('CONNECTION', {
                'id': 'c1', 'gatewayUrl': 'https://pay.example.com', 'apiKey': 'mk_test_abcdefgh1234',
                'webhookSecret': 'whsec_abcdefgh5678', 'storefrontUrl': 'https://staff.example.com',
                'inventreeUrl': 'https://inventree.example.com', 'reader': self.user.pk, 'readerName': self.user.username,
                'merchantCode': 'shop', 'environment': 'TEST',
            })
        self.set_up(enabled=True, address=SITE, areas=[{'name': 'Kampala', 'fee': 5000}, {'name': 'Entebbe', 'fee': 9000}])
        self.key = self.client.post(BASE + 'key/').json()['key']
        self.server = self.client_class(enforce_csrf_checks=True)
        self.gateway = Gateway()
        patch = mock.patch.object(remote.requests, 'request', self.gateway)
        patch.start()
        self.addCleanup(patch.stop)
        self.coffee = self.part('Coffee', 12000, 5)
        self.tea = self.part('Tea', 3000, 40)

    def set_up(self, status=200, **changed):
        answer = self.client.put(BASE + 'settings/', changed, format='json')
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def part(self, name, price, stock, **fields):
        part = Part.objects.create(name=name, description='x', salable=True, **fields)
        part.tags.add('shop')
        model = Part._meta.get_field('salepricebreaks').related_model
        model.objects.create(part=part, quantity=1, price=price, price_currency='UGX')
        if stock:
            StockItem.objects.create(part=part, quantity=stock)
        return part

    def send(self, method, path, body=None, key=None):
        headers = {'HTTP_X_SHOP_KEY': self.key if key is None else key}
        response = getattr(self.server, method)(BASE + path, body, format='json', **headers)
        self.assertEqual(response['Cache-Control'], 'no-store')
        return response.status_code, response.json()

    def details(self, checkout='checkout-0000000000001', **changed):
        return {
            'checkout': checkout, 'visitor': VISITOR, 'items': [{'product': self.coffee.pk, 'quantity': 2}],
            'name': 'Sarah N.', 'phone': '0772 123 456', 'email': 'sarah@example.com', 'area': 1, 'line1': 'Plot 5, Acacia Ave',
            'note': 'Call first', 'total': 29000, **changed,
        }

    def buy(self, status=201, **changed):
        found, body = self.send('post', 'orders/', self.details(**changed))
        self.assertEqual(found, status, body)
        return body

    def number(self, count):
        return f'checkout-{count:013}'

    def order(self, bought):
        return SalesOrder.objects.get(reference=bought['reference'])

    def free(self, part):
        return int(part.stock_items.get().unallocated_quantity())

    def state(self, bought):
        cache.clear()
        status, body = self.send('get', f'orders/{bought["token"]}/')
        self.assertEqual(status, 200, body)
        return body['state']

    def session(self, bought, page=1, **changed):
        found = self.gateway.sessions[f'{bought["reference"]}-WEB{page}']
        found.update(changed)
        return found

    def later(self, order, **ago):
        """Lets time pass for an order."""
        order.refresh_from_db()
        moved = orders._iso(orders._now() - datetime.timedelta(**ago))
        order.metadata[orders.MARK]['until'] = moved
        for attempt in order.metadata[orders.ATTEMPTS]['attempts']:
            attempt['requestedAt'] = moved
        SalesOrder.objects.filter(pk=order.pk).update(metadata=order.metadata)
        cache.clear()

    def planned(self, task):
        return [ast.literal_eval(row.args) for row in Schedule.objects.filter(func=getattr(orders, task))]


@override_settings(PLUGIN_TESTING_SETUP=True)
class OrdersTest(ShopTestCase):
    """Orders through the addresses that the shop's server uses."""

    # Placing

    def test_an_order_holds_its_stock_and_can_be_paid(self):
        bought = self.buy()
        order = self.order(bought)
        self.assertEqual((order.status, order.total_price.amount, order.currency), (SalesOrderStatus.IN_PROGRESS.value, 29000, 'UGX'))
        # Staff apps list the shop's orders by their customer.
        self.assertEqual(self.client.get(f'/plugin/{SLUG}/summary/').json()['shop'], {'enabled': True, 'customer': order.customer_id})
        self.assertEqual(self.free(self.coffee), 3)
        self.assertEqual((order.contact.name, order.contact.phone, order.contact.email),
                         ('Sarah N.', '+256772123456', 'sarah@example.com'))
        self.assertEqual((order.address.line1, order.address.postal_city, order.address.shipping_notes, order.address.primary),
                         ('Plot 5, Acacia Ave', 'Kampala', 'Call first', False))
        reference = f'{order.reference}-WEB1'
        self.assertEqual(bought['pay'], f'https://pay.example.com/c/{reference}')
        self.assertEqual(self.gateway.asked, [{
            'amount': 29000, 'currency': 'UGX', 'merchantReference': reference, 'description': f'Order {order.reference}',
            'returnUrl': f'{SITE}/orders/{bought["token"]}', 'expiresInSeconds': 1800,
        }])
        self.assertEqual(self.planned('RELEASE'), [(order.pk,)])

    def test_the_payment_attempt_is_written_as_the_storefront_reads_it(self):
        attempt = self.order(self.buy()).metadata['depot_ledger_mobile_money']['attempts'][0]
        self.assertRegex(attempt.pop('requestedAt'), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        reference = attempt['reference']
        self.assertEqual(attempt, {
            'reference': reference, 'id': f'session-{reference}', 'amount': 29000, 'currency': 'UGX', 'network': '', 'phone': '',
            'qr': {'url': f'https://pay.example.com/c/{reference}', 'expiresAt': '2027-01-01T00:00:00Z', 'stage': 'scan',
                   'last': '', 'online': True, 'methods': ['MOBILE_MONEY']},
            'status': 'PENDING', 'reason': '', 'transaction': '', 'requestedBy': 'online shop', 'completedAt': None,
            'recorded': False, 'test': True, 'account': 'inventree',
        })

    def test_the_same_checkout_is_the_same_order(self):
        first, second = self.buy(), self.buy()
        self.assertEqual(first, second)
        self.assertEqual(SalesOrder.objects.count(), 1)
        self.assertEqual(self.free(self.coffee), 3)

    def test_the_last_ones_are_sold_once(self):
        self.buy(items=[{'product': self.coffee.pk, 'quantity': 4}], total=53000)
        body = self.buy(409, checkout=self.number(2))
        self.assertEqual((body['quote']['ok'], body['quote']['lines'][0]['problem'], body['quote']['lines'][0]['left']),
                         (False, 'SHORT', 1))
        self.assertEqual(SalesOrder.objects.count(), 1)
        self.assertEqual(Contact.objects.count(), 1)

    def test_a_changed_price_is_told_before_it_is_paid(self):
        self.coffee.salepricebreaks.update(price=13000)
        body = self.buy(409)
        self.assertEqual((body['quote']['ok'], body['quote']['total']), (True, 31000.0))
        self.assertEqual(SalesOrder.objects.count(), 0)
        self.buy(total=31000)

    def test_stock_from_several_places_oldest_first(self):
        StockItem.objects.create(part=self.coffee, quantity=10)
        StockItem.objects.create(part=self.coffee, quantity=1, serial='7')
        order = self.order(self.buy(items=[{'product': self.coffee.pk, 'quantity': 7}], total=89000))
        self.assertEqual([(row.item.serial, int(row.quantity)) for row in order.allocations().order_by('pk')],
                         [(None, 5), (None, 2)])

    def test_quantity_prices_services_and_cents(self):
        service = self.part('Gift wrap', 500, 0, virtual=True)
        model = Part._meta.get_field('salepricebreaks').related_model
        model.objects.create(part=self.tea, quantity=10, price='2500.05', price_currency='UGX')
        items = [{'product': self.tea.pk, 'quantity': 10}, {'product': service.pk, 'quantity': 1}]
        status, priced = self.send('post', 'quote/', {'items': items, 'area': None})
        # The gateway takes whole amounts.
        self.assertEqual((status, priced['total'], priced['delivery']), (200, 25501.0, 0.0))
        order = self.order(self.buy(items=items, area=None, total=25501))
        self.assertEqual(self.gateway.asked[0]['amount'], 25501)
        self.assertEqual(order.allocations().count(), 1)

    def test_pickup_never_shows_another_buyers_address(self):
        self.buy()
        order = self.order(self.buy(checkout=self.number(2), area=None, line1='', total=24000))
        self.assertEqual(order.address.title, 'Pickup')
        self.assertEqual(order.customer.primary_address, order.address)
        self.assertEqual(order.customer.name, 'Online customer')

    def test_wrong_details(self):
        for field, value in (
            ('name', ''), ('phone', '12'), ('phone', None), ('email', 'nobody'), ('area', 9), ('line1', ''), ('line1', 'x' * 51),
            ('items', []), ('items', [{'product': 1, 'quantity': 0}]), ('items', [{'product': 1, 'quantity': 1.5}]),
            ('items', [{'product': 1, 'quantity': 1}] * 2), ('items', 'x'), ('checkout', 'short'), ('visitor', ''),
            ('total', 'much'), ('total', None), ('total', True),
        ):
            self.assertEqual(set(self.buy(400, **{field: value})['errors']), {field}, value)
        self.set_up(pickup=False)
        self.assertEqual(set(self.buy(400, area=None)['errors']), {'area'})
        self.assertEqual(SalesOrder.objects.count(), 0)

    def test_an_unpublished_part_cannot_be_bought(self):
        self.coffee.tags.clear()
        self.assertEqual(self.buy(409)['quote']['lines'], [{'product': self.coffee.pk, 'quantity': 2, 'problem': 'GONE'}])

    def test_unpaid_orders_are_limited(self):
        self.set_up(perVisitor=2, perPhone=3, perShop=4)
        small = {'items': [{'product': self.tea.pk, 'quantity': 1}], 'total': 8000}
        first = self.buy(checkout=self.number(1), **small)
        self.buy(checkout=self.number(2), **small)
        self.buy(429, checkout=self.number(3), phone='0701000000', **small)
        self.buy(checkout=self.number(4), visitor='1.1.1.1', **small)
        self.buy(429, checkout=self.number(5), visitor='2.2.2.2', phone='+256 772-123456', **small)
        self.buy(checkout=self.number(6), visitor='2.2.2.2', phone='0701000000', **small)
        self.buy(429, checkout=self.number(7), visitor='3.3.3.3', phone='0702000000', **small)
        # A paid one no longer counts.
        self.record(self.order(first), 8000)
        self.buy(checkout=self.number(8), visitor='3.3.3.3', phone='0702000000', **small)
        self.assertNotIn(VISITOR, json.dumps(self.order(first).metadata))

    def record(self, order, amount):
        order.refresh_from_db()
        order.metadata['depot_ledger_payment'] = {'due_date': None, 'entries': [{'id': 'x', 'amount': amount}]}
        SalesOrder.objects.filter(pk=order.pk).update(metadata=order.metadata)

    # Who may ask

    def test_only_the_shops_server_may_order(self):
        for key in ('', 'shop_wrong', self.key[:-1]):
            for method, path in (('post', 'quote/'), ('post', 'orders/'), ('get', 'orders/1-x/'), ('post', 'orders/1-x/pay/')):
                self.assertEqual(self.send(method, path, self.details(), key=key)[0], 403)
        new = self.client.post(BASE + 'key/').json()['key']
        self.assertEqual(self.send('post', 'orders/', self.details())[0], 403)
        self.key = new
        self.buy()

    def test_only_superusers_make_the_key_and_nobody_reads_it(self):
        self.assertIn(self.client_class().post(BASE + 'key/').status_code, (401, 403))
        shown = json.dumps(self.set_up())
        self.assertNotIn(self.key, shown)
        self.assertNotIn(store.checkout()['keyHash'], shown)

    def test_an_order_is_only_shown_to_who_has_its_link(self):
        bought = self.buy()
        pk, secret = bought['token'].split('-')
        for token in (pk, f'{pk}-', f'{pk}-{"0" * 32}', f'{int(pk) + 1}-{secret}', bought['reference'], f'{pk}-{secret.upper()}x'):
            self.assertEqual(self.send('get', f'orders/{token}/')[0], 404, token)
        status, body = self.send('get', f'orders/{bought["token"]}/')
        self.assertEqual((status, body['state'], body['total'], body['delivery']),
                         (200, 'UNPAID', 29000.0, {'name': 'Kampala', 'fee': 5000.0}))
        for personal in ('Sarah', '772', 'sarah@', 'Acacia'):
            self.assertNotIn(personal, json.dumps(body))

    def test_an_order_of_staff_has_no_link(self):
        order = SalesOrder.objects.create(customer=orders._customer(), reference='SO-9001')
        self.assertIsNone(orders.find(orders._token(order.pk, '')))

    def test_orders_need_everything_set_up(self):
        info = lambda: self.server.get(BASE + 'info/').json()
        self.assertEqual((info()['ordering'], info()['test'], [area['name'] for area in info()['areas']]),
                         (True, True, ['Kampala', 'Entebbe']))
        self.assertEqual(self.set_up(address='')['missing'], ['NO_ADDRESS'])
        self.assertFalse(info()['ordering'])
        self.buy(503)
        self.assertEqual(self.set_up(address=SITE, areas=[], pickup=False)['missing'], ['NO_DELIVERY'])
        store.remove('x')
        self.assertIn('NOT_CONNECTED', self.set_up(pickup=True)['missing'])

    def test_settings(self):
        wrong = self.set_up(400, address='shop', holdMinutes=5, perShop='x', pickup=1, areas=[{'name': 'A', 'fee': -1}])
        self.assertEqual(set(wrong['errors']), {'address', 'holdMinutes', 'perShop', 'pickup', 'areas'})
        self.assertIn('areas', self.set_up(400, areas=[{'name': 'A', 'fee': 1}, {'name': 'a', 'fee': 2}])['errors'])
        # An area keeps its number, so a checkout that is open still means the same one.
        changed = self.set_up(areas=[{'name': 'Jinja', 'fee': 1}, {'name': 'entebbe', 'fee': 2}])
        self.assertEqual([(area['id'], area['name']) for area in changed['areas']], [(3, 'Jinja'), (2, 'entebbe')])
        self.assertIn('areas', self.set_up(400, areas=[{'name': f'{"é" * 37}{n:03}', 'fee': 9} for n in range(30)])['errors'])
        self.assertEqual(len(store.areas()), 2)
        self.set_up(areas=[{'name': f'Area number {n}', 'fee': 10_000} for n in range(30)])

    # Paying

    def test_a_gateway_that_is_down_leaves_an_order_that_can_be_paid_later(self):
        self.gateway.down = True
        bought = self.buy()
        self.assertIsNone(bought['pay'])
        self.assertEqual(self.state(bought), 'UNKNOWN')
        self.assertEqual(self.send('post', f'orders/{bought["token"]}/pay/')[0], 502)
        self.gateway.down = False
        self.assertEqual(self.state(bought), 'UNPAID')
        url = f'https://pay.example.com/c/{bought["reference"]}-WEB1'
        self.assertEqual(self.send('post', f'orders/{bought["token"]}/pay/'), (200, {'pay': url}))

    def test_a_page_whose_answer_was_lost_is_found_again(self):
        bought = self.buy()
        order = self.order(bought)
        order.metadata[orders.ATTEMPTS]['attempts'][0]['id'] = ''
        orders._save(order)
        self.set_up(holdMinutes=60)
        self.assertEqual(self.send('post', f'orders/{bought["token"]}/pay/'), (200, {'pay': bought['pay']}))
        self.assertEqual(len(self.gateway.sessions), 1)

    def test_an_order_that_cannot_be_paid_is_not_kept(self):
        for code, words in (('AMOUNT_LIMIT_EXCEEDED', "This amount can't"), ('BILLING_BLOCKED', "The shop can't take payments")):
            self.gateway.refuse = (422, {'code': code, 'detail': 'About the merchant'})
            body = self.buy(422, checkout=f'checkout-{code}')
            self.assertTrue(body['detail'].startswith(words), body)
            self.assertEqual(self.free(self.coffee), 5)
        order = SalesOrder.objects.latest('pk')
        self.assertEqual(order.status, SalesOrderStatus.CANCELLED.value)
        self.assertEqual(order.metadata[orders.ATTEMPTS]['attempts'][0]['status'], 'FAILED')

    def test_a_new_page_when_the_first_ran_out(self):
        bought = self.buy()
        pay = lambda: self.send('post', f'orders/{bought["token"]}/pay/')
        self.session(bought, status='PENDING', attemptsRemaining=0)
        self.assertEqual(pay()[1]['pay'], bought['pay'])
        self.session(bought, status='OPEN')
        self.assertTrue(pay()[1]['pay'].endswith('-WEB2'))
        self.assertTrue(pay()[1]['pay'].endswith('-WEB2'))
        self.session(bought, 2, status='EXPIRED')
        self.assertTrue(pay()[1]['pay'].endswith('-WEB3'))
        self.session(bought, 3, status='EXPIRED')
        self.assertEqual(pay()[0], 409)
        self.assertEqual(self.free(self.coffee), 3)

    def test_paid_is_what_the_gateway_says(self):
        bought = self.buy()
        order = self.order(bought)
        self.assertEqual(self.state(bought), 'UNPAID')
        self.session(bought, status='PENDING')
        self.assertEqual(self.state(bought), 'PAYING')
        self.session(bought, status='PAID')
        with mock.patch('InvenTree.tasks.offload_task') as task:
            self.assertEqual(self.state(bought), 'PAID')
            self.assertEqual(task.call_args.args[1], f'{bought["reference"]}-WEB1')
        self.assertEqual(self.send('post', f'orders/{bought["token"]}/pay/')[0], 409)
        self.record(order, 1000)
        self.assertEqual(self.state(bought), 'PART_PAID')
        self.record(order, 29000)
        self.gateway.down = True
        self.assertEqual(self.state(bought), 'PAID')
        SalesOrder.objects.filter(pk=order.pk).update(status=SalesOrderStatus.SHIPPED.value)
        self.assertEqual(self.state(bought), 'SENT')

    # Letting go

    def test_an_unpaid_order_gives_its_stock_back(self):
        bought = self.buy()
        order = self.order(bought)
        self.later(order, minutes=1)
        self.session(bought, status='EXPIRED')
        orders.release(order.pk)
        order.refresh_from_db()
        self.assertEqual((order.status, self.free(self.coffee), self.state(bought)),
                         (SalesOrderStatus.CANCELLED.value, 5, 'CANCELLED'))
        self.assertEqual(self.planned('FORGET'), [(order.pk,)])
        self.assertEqual(self.send('post', f'orders/{bought["token"]}/pay/')[0], 409)
        # Money that comes after all is to be given back.
        self.session(bought, status='PAID')
        self.assertEqual(self.state(bought), 'REFUND')

    def test_an_order_that_may_be_paid_is_kept(self):
        bought = self.buy()
        order = self.order(bought)
        self.later(order, minutes=1)
        for status in ('OPEN', 'PENDING', 'PAID'):
            self.session(bought, status=status)
            orders.release(order.pk)
        self.gateway.down = True
        orders.release(order.pk, 3)
        self.gateway.down = False
        self.gateway.sessions.clear()
        # A proxy's 404 is no answer of the gateway.
        with mock.patch.object(Gateway, 'answer', staticmethod(lambda status, body: mock.Mock(status_code=404, json=lambda: {}))):
            orders.release(order.pk)
        order.refresh_from_db()
        self.assertEqual((order.status, self.free(self.coffee)), (SalesOrderStatus.IN_PROGRESS.value, 3))
        # It looks again each time but after PAID.
        self.assertEqual(sorted(self.planned('RELEASE')), [(order.pk,)] * 3 + [(order.pk, 1), (order.pk, 4)])

    def test_an_order_with_time_left_is_kept(self):
        bought = self.buy()
        self.session(bought, status='CANCELLED')
        orders.release(self.order(bought).pk)
        self.assertEqual(self.free(self.coffee), 3)

    def test_a_payment_that_staff_asked_for_counts_too(self):
        order = self.order(self.buy())
        reference = f'{order.reference}-MM2'
        order.metadata[orders.ATTEMPTS]['attempts'].append({'reference': reference, 'id': 'p2', 'status': 'PENDING'})
        orders._save(order)
        self.later(order, minutes=5)
        self.gateway.sessions[f'{order.reference}-WEB1']['status'] = 'EXPIRED'
        self.gateway.payments[reference] = {'status': 'PENDING'}
        orders.release(order.pk)
        self.assertEqual(self.free(self.coffee), 3)
        self.gateway.payments[reference] = {'status': 'FAILED'}
        orders.release(order.pk)
        self.assertEqual(self.free(self.coffee), 5)

    def test_staff_who_began_to_send_it_or_recorded_money_keep_it(self):
        for begin in (
            lambda order: self.record(order, 1),
            lambda order: order.allocations().update(shipment=SalesOrderShipment.objects.create(order=order, reference='77')),
        ):
            bought = self.buy(checkout=f'checkout-of-a-buyer-{SalesOrder.objects.count()}')
            order = self.order(bought)
            self.later(order, minutes=5)
            self.session(bought, status='EXPIRED')
            begin(order)
            orders.release(order.pk)
            order.refresh_from_db()
            self.assertEqual(order.status, SalesOrderStatus.IN_PROGRESS.value)

    def test_a_buyer_who_starts_again_in_the_same_instant_wins(self):
        bought = self.buy()
        order = self.order(bought)
        self.later(order, minutes=1)
        self.session(bought, status='EXPIRED')
        real = orders._standing

        def meanwhile(gateway, attempt):
            standing = real(gateway, attempt)
            self.send('post', f'orders/{bought["token"]}/pay/')
            return standing

        with mock.patch.object(orders, '_standing', meanwhile):
            orders.release(order.pk)
        # Its time was read before the new page, so only the count of pages tells.
        self.assertFalse(orders._cancel(order.pk, 1))
        self.assertEqual(self.free(self.coffee), 3)

    def test_a_release_that_was_lost_is_planned_again(self):
        order = self.order(self.buy())
        Schedule.objects.all().delete()
        self.later(order, hours=2)
        self.buy(checkout=self.number(2), items=[{'product': self.tea.pk, 'quantity': 1}], total=8000)
        self.assertIn((order.pk,), self.planned('RELEASE'))

    def test_details_of_orders_that_came_to_nothing_are_deleted(self):
        from auditlog import get_logentry_model

        kept, gone = self.order(self.buy()), self.order(self.buy(checkout=self.number(2), items=[
            {'product': self.tea.pk, 'quantity': 1}], total=8000, name='Peter Okello'))
        orders.forget(gone.pk)
        gone.refresh_from_db()
        self.assertEqual(gone.contact.name, 'Peter Okello')
        gone.cancel_order()
        orders.forget(gone.pk)
        gone.refresh_from_db()
        self.assertEqual((gone.contact, gone.address), (None, None))
        self.assertEqual((Contact.objects.get(), Address.objects.count()), (kept.contact, 2))
        self.assertFalse([entry for entry in get_logentry_model().objects.all() if 'Okello' in str(entry.changes) + str(entry.object_repr)])
        # With money to give back, they are needed.
        kept.cancel_order()
        self.record(kept, 29000)
        orders.forget(kept.pk)
        self.assertEqual(Contact.objects.count(), 1)
