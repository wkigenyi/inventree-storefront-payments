"""What buyers are told after they paid. Run inside InvenTree: see README.md, Development."""

import datetime
from unittest import mock

from django.test import override_settings

from company.models import Contact
from order.models import SalesOrder, SalesOrderShipment
from order.status_codes import SalesOrderStatus

from inventree_storefront_payments import mails, orders, store
from inventree_storefront_payments.tests import test_orders

ORDERS = '/api/metadata/salesorder/'


@override_settings(PLUGIN_TESTING_SETUP=True, TESTING_BYPASS_MAILCHECK=True)
class MailsTest(test_orders.ShopTestCase):
    """The worker's tasks run at once here, and the mail is caught instead of sent."""

    def setUp(self):
        super().setUp()
        self.mail, self.told = [], 0
        patch = mock.patch('InvenTree.tasks.offload_task', self.work)
        patch.start()
        self.addCleanup(patch.stop)

    def work(self, task, *args, **kwargs):
        if task == mails.TELL:
            self.told += 1
            mails.tell(*args)
        elif getattr(task, '__name__', '') == 'issue_mail':
            self.mail.append(kwargs)
        return True

    def pay(self, order, amount=29000):
        """As the staff's app records a payment."""
        entries = [{'id': 'a', 'amount': amount, 'method': 'MTN', 'date': '2027-01-01'}]
        with self.captureOnCommitCallbacks(execute=True):
            answer = self.client.patch(f'{ORDERS}{order.pk}/', {'metadata': {orders.PAYMENTS: {'entries': entries}}}, format='json')
        self.assertEqual(answer.status_code, 200, answer.content)

    def pack(self, order, lines=None, reference='77'):
        shipment = SalesOrderShipment.objects.create(order=order, reference=reference)
        found = order.allocations()
        (found.filter(line__in=lines) if lines else found).update(shipment=shipment)
        return shipment

    def send_off(self, shipment, **fields):
        """As InvenTree completes a shipment."""
        shipment.shipment_date = datetime.date(2027, 1, 2)
        for name, value in fields.items():
            setattr(shipment, name, value)
        with self.captureOnCommitCallbacks(execute=True):
            shipment.save()

    def subjects(self):
        return [mail['subject'].split(': ')[1] for mail in self.mail]

    def test_paid_then_sent(self):
        self.set_up(name='Coffee\nShop', email='hello@example.com', phone='0772 000 000')
        with self.captureOnCommitCallbacks(execute=True):
            bought = self.buy()
        order = self.order(bought)
        self.assertEqual((self.mail, self.told), ([], 0), 'nothing before a payment')
        self.pay(order)
        [mail] = self.mail
        self.assertEqual((mail['recipients'], mail['headers']), (['sarah@example.com'], {'Reply-To': 'hello@example.com'}))
        self.assertEqual(mail['subject'], f'Coffee Shop: order {order.reference} is paid')
        for text in ('Hello Sarah N.,', 'UGX 29,000', '2 x Coffee', f'{test_orders.SITE}/orders/{bought["token"]}', 'THIS IS A TEST', '0772 000 000'):
            self.assertIn(text, mail['body'])
        self.pay(order)
        self.assertEqual((len(self.mail), self.told), (1, 2), 'told once, however often it is saved')
        shipment = self.pack(order)
        self.send_off(shipment, tracking_number='TR-1', link='https://track.example.com/TR-1')
        self.assertIn(f'Your order {order.reference} was sent.', self.mail[1]['body'])
        self.assertIn('Tracking number: TR-1\nhttps://track.example.com/TR-1', self.mail[1]['body'])
        self.send_off(shipment, delivery_date=datetime.date(2027, 1, 3))
        self.assertEqual(self.subjects(), [f'order {order.reference} is paid', f'order {order.reference} is on its way'])

    def test_told_is_not_lost_when_staff_save_the_order_at_the_same_moment(self):
        order = self.order(self.buy())
        old = SalesOrder.objects.get(pk=order.pk)
        self.pay(order)
        old.metadata = {**old.metadata, orders.PAYMENTS: {'entries': [{'amount': 29000}]}}
        with self.captureOnCommitCallbacks(execute=True):
            old.save()
        self.assertEqual((len(self.mail), self.told), (1, 2))

    def test_in_parts(self):
        order = self.order(self.buy(items=[{'product': self.coffee.pk, 'quantity': 1}, {'product': self.tea.pk, 'quantity': 1}], total=20000))
        self.pay(order, 20000)
        first, second = order.lines.order_by('pk')
        self.send_off(self.pack(order, [first]))
        self.send_off(self.pack(order, [second], '78'))
        self.assertIn('Part of your order', self.mail[1]['body'])
        self.assertIn('Your order', self.mail[2]['body'].split('\n\n')[2])

    def test_a_pickup_is_not_on_its_way(self):
        self.set_up(pickupPlace='Shop 4')
        order = self.order(self.buy(area=None, line1='', note='', total=24000))
        self.pay(order, 24000)
        self.send_off(self.pack(order))
        self.assertEqual(len(self.mail), 1)
        self.assertIn('Collect it at Shop 4. Bring your order number.', self.mail[0]['body'])

    def test_cancelled_after_it_was_paid(self):
        for paid in (False, True):
            order = self.order(self.buy(checkout=self.number(paid)))
            if paid:
                self.pay(order)
                order.refresh_from_db()
            with self.captureOnCommitCallbacks(execute=True):
                order.cancel_order()
        self.assertEqual(self.subjects(), [f'order {order.reference} is paid', f'order {order.reference} was cancelled'])
        self.assertIn('UGX 29,000 for it, which we owe back to you', self.mail[1]['body'])

    def test_who_gets_none(self):
        order = self.order(self.buy(email=''))
        self.pay(order)
        part_paid = self.order(self.buy(checkout=self.number(2)))
        self.pay(part_paid, 1000)
        Contact.objects.filter(pk=part_paid.contact_id).update(email='')
        self.assertEqual(self.mail, [])

    def emails(self):
        return self.server.get(test_orders.BASE + 'info/').json()['emails']

    def test_old_news_is_not_sent_later(self):
        self.assertTrue(self.emails())
        for number, mail_server in enumerate((True, False)):
            order = self.order(self.buy(checkout=self.number(number)))
            self.set_up(emails=not mail_server)
            with override_settings(TESTING_BYPASS_MAILCHECK=mail_server):
                self.assertFalse(self.emails())
                self.pay(order)
            self.set_up(emails=True)
            self.pay(order)
        self.assertEqual((self.mail, self.told), ([], 4))

    def test_nothing_once_the_plugin_is_off(self):
        order = self.order(self.buy())
        with mock.patch.object(store, 'active', return_value=False):
            self.pay(order)
        self.assertEqual(self.mail, [])

    def test_odd_metadata_does_not_stop_staff(self):
        order = self.order(self.buy())
        for odd in ({orders.PAYMENTS: {'entries': ['x']}}, {orders.PAYMENTS: 'x'}, {orders.MARK: 'x'}):
            answer = self.client.patch(f'{ORDERS}{order.pk}/', {'metadata': odd}, format='json')
            self.assertEqual(answer.status_code, 200)

    # What the order's page follows

    def test_tracking(self):
        bought = self.buy(items=[{'product': self.coffee.pk, 'quantity': 1}, {'product': self.tea.pk, 'quantity': 1}], total=20000)
        order = self.order(bought)
        self.pay(order, 20000)
        self.assertEqual(self.state(bought), 'PAID')
        first, second = order.lines.order_by('pk')
        shipment = self.pack(order, [first])
        self.assertEqual(self.state(bought), 'PREPARING')
        self.send_off(shipment, tracking_number='TR-1', link='ftp://x')
        self.assertEqual(self.state(bought), 'PART_SENT')
        other = self.pack(order, [second], '78')
        self.send_off(other)
        self.assertEqual(self.state(bought), 'SENT')
        self.send_off(shipment, delivery_date=datetime.date(2027, 1, 3))
        self.assertEqual(self.state(bought), 'SENT')
        SalesOrder.objects.filter(pk=order.pk).update(status=SalesOrderStatus.COMPLETE.value)
        self.assertEqual(self.state(bought), 'SENT')
        self.send_off(other, delivery_date=datetime.date(2027, 1, 3))
        self.assertEqual(self.state(bought), 'DELIVERED')
        self.assertEqual(self.send('get', f'orders/{bought["token"]}/')[1]['shipments'], [
            {'sentAt': '2027-01-02', 'deliveredAt': '2027-01-03', 'tracking': 'TR-1', 'link': ''},
            {'sentAt': '2027-01-02', 'deliveredAt': '2027-01-03', 'tracking': '', 'link': ''},
        ])
