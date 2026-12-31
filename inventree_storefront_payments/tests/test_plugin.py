"""Run inside InvenTree: see README.md, Development."""

import ast
import contextvars
import hashlib
import hmac
import json
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ObjectDoesNotExist
from django.test import override_settings

from common.settings import set_global_setting
from InvenTree.unit_test import InvenTreeAPITestCase
from plugin.models import PluginSetting
from plugin.registry import registry
from users.models import ApiToken

from inventree_storefront_payments import addresses, checks, remote, reports, store
from inventree_storefront_payments.version import VERSION
from inventree_storefront_payments.plugin import SLUG

BASE = f'/plugin/{SLUG}/'
KEY = 'mk_test_abcdefgh1234'
SECRET = 'whsec_abcdefgh5678'
SHOP = 'https://shop.example.com'
HERE = 'https://inventree.example.com'


class World:
    """A gateway and a storefront that work, until a test breaks something."""

    def __init__(self, case):
        self.case = case
        self.environment = 'TEST'
        self.currencies = ['UGX']
        self.key = KEY
        self.secret = SECRET
        self.available = True
        self.webhook_url = f'{HERE}{BASE}webhook/'
        self.problem = None
        self.calls = []
        self.busy = False
        self.recording = 200
        # What the storefront and the gateway were last sent.
        self.reported = []
        self.asked = []
        self.payment = {'id': 'p1', 'merchantReference': None}

    def __call__(self, method, url, headers=None, json=None, params=None, **kwargs):
        self.calls.append((method, url))
        assert kwargs['allow_redirects'] is False
        if url.startswith(SHOP):
            return self.storefront(url, json)
        if headers['Authorization'] != f'Bearer {self.key}':
            return self.answer(401, {'code': 'UNAUTHORIZED'})
        if url.endswith('/capabilities'):
            limits = [{'currency': c, 'minAmount': 500, 'maxAmount': 5000000} for c in self.currencies]
            return self.answer(200, {
                'merchantCode': 'shop', 'environment': self.environment, 'currencies': self.currencies,
                'paymentMethods': [{'method': 'MOBILE_MONEY', 'available': self.available, 'limits': limits,
                                    'unavailableReason': None if self.available else 'No network'}],
                'webhook': {'url': self.webhook_url, 'state': 'UNTESTED', 'problem': self.problem},
            })
        if url.endswith('/webhooks/test'):
            self.test_answer = self.deliver({'type': 'webhook.test'})
            return self.answer(202, {'webhookId': 'w1'})
        if url.endswith('/webhooks/w1'):
            return self.answer(200, {'status': 'DELIVERED' if self.test_answer == 200 else 'PENDING', 'attempts': 1,
                                     'lastResponseCode': self.test_answer})
        self.asked.append({'method': method, 'url': url, 'json': json, 'params': params, 'key': headers.get('Idempotency-Key')})
        if method == 'GET' and url.endswith('/payments/p1'):
            return self.answer(200, self.payment)
        return self.answer(202 if method == 'POST' else 200, {'id': 'p1', 'status': 'PENDING'})

    def deliver(self, event, secret=None, at=None, header=None):
        """Sends a webhook as the gateway does: not signed in, signed over its bytes."""
        raw = json.dumps(event).encode()
        sent = str(int(at or time.time()))
        signature = hmac.new((secret or self.secret).encode(), f'{sent}.'.encode() + raw, hashlib.sha256).hexdigest()
        # In a context of its own: this request can come in the middle of another.
        return contextvars.copy_context().run(
            self.case.client_class(enforce_csrf_checks=True).post, f'{BASE}webhook/', raw, content_type='application/json',
            HTTP_X_SIGNATURE=f't={sent},v1={signature}' if header is None else header).status_code

    def storefront(self, url, body):
        """Works in InvenTree with the token it was sent, as the real one does."""
        if self.busy:
            return self.answer(429, {})
        me = contextvars.copy_context().run(
            self.case.client_class().get, '/api/user/me/', HTTP_AUTHORIZATION=f'Token {body["token"]}')
        if body['server'] != HERE or me.status_code != 200:
            return self.answer(502, {})
        if url.endswith('/connection-check'):
            return self.answer(200, {'username': me.json()['username']})
        assert url.endswith('/report')
        self.reported.append({**body, 'as': me.json()['username']})
        return self.answer(self.recording, {})

    @staticmethod
    def answer(status, body):
        response = mock.Mock(status_code=status)
        response.json.return_value = body
        return response


@override_settings(PLUGIN_TESTING_SETUP=True)
class PluginTest(InvenTreeAPITestCase):
    """The whole plugin through its addresses."""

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
        users = get_user_model().objects
        self.reader = users.create_user('storefront', password='x')
        group = Group.objects.create(name='storefront')
        for name in ('sales_order', 'stock'):
            rule = group.rule_sets.get(name=name)
            rule.can_view = rule.can_add = rule.can_change = rule.can_delete = True
            rule.save()
        self.reader.groups.add(group)
        self.staff = users.create_user('clerk', password='x', is_staff=True)
        self.world = World(self)
        for patch in (mock.patch.object(remote.requests, 'request', self.world),
                      mock.patch.object(checks, 'WEBHOOK_WAIT_SECONDS', 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def details(self, **changed):
        return {'gatewayUrl': 'https://pay.example.com', 'apiKey': KEY, 'webhookSecret': SECRET, 'storefrontUrl': SHOP,
                'inventreeUrl': HERE, 'reader': 'storefront', 'environment': 'TEST', **changed}

    def connect(self, expected=200, **changed):
        response = self.client.post(f'{BASE}connect/', self.details(**changed), format='json')
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def order(self, price=5000, currency='UGX', status=20):
        """An issued sales order with one line."""
        from company.models import Company
        from order.models import SalesOrder, SalesOrderExtraLine

        customer = Company.objects.create(name=f'Customer {Company.objects.count()}', is_customer=True, currency=currency)
        order = SalesOrder.objects.create(customer=customer, reference=f'SO-{SalesOrder.objects.count() + 9001}')
        SalesOrderExtraLine.objects.create(order=order, quantity=1, price=price, price_currency=currency)
        order.refresh_from_db()
        SalesOrder.objects.filter(pk=order.pk).update(status=status)
        order.refresh_from_db()
        return order

    def ask(self, method, path, user=None, **more):
        if user:
            self.client.force_login(user)
        return self.client.post(f'{BASE}gateway/', {'method': method, 'path': f'/api/v1/{path}', **more}, format='json')

    def pay(self, order, **changed):
        body = {'amount': 5000, 'currency': 'UGX', 'msisdn': '+256770000001', 'provider': 'MTN',
                'merchantReference': f'{order.reference}-MM1', 'description': 'x', **changed}
        return self.ask('POST', 'payments', body=body).json()

    def stored(self):
        return store.state()[1]

    def status_now(self):
        return self.client.get(f'{BASE}status/').json()

    def failed_check(self, body):
        return next(check['key'] for check in body['checks'] if check['status'] == 'failed')

    def raw(self, key):
        return PluginSetting.objects.get(plugin=registry.get_plugin_config(SLUG), key=key)

    def test_a_good_connection_is_saved_encrypted(self):
        body = self.connect()
        self.assertTrue(body['saved'])
        self.assertEqual({c['status'] for c in body['checks']}, {'passed'})
        self.assertEqual((body['state'], body['version']), ('CONNECTED', VERSION))
        self.assertFalse(body['testing'])
        for text in (json.dumps(body), json.dumps(self.status_now()), *(s.value for s in PluginSetting.objects.all())):
            self.assertNotIn(KEY, text)
            self.assertNotIn(SECRET, text)
        self.assertEqual((self.stored()['apiKey'], self.stored()['webhookSecret']), (KEY, SECRET))
        self.assertIsNone(store.candidate())
        self.assertEqual(body['connection']['webhookUrl'], f'{HERE}{BASE}webhook/')

    def test_each_failing_check_leaves_the_connection_in_use(self):
        self.connect()
        before = self.stored()
        for check, broken, sent in [
            ('gateway', {'key': 'other'}, {}),
            ('environment', {'environment': 'LIVE'}, {}),
            ('currency', {'currencies': ['KES']}, {}),
            ('methods', {'available': False}, {}),
            ('storefront', {}, {'inventreeUrl': 'https://other.example.com'}),
            ('webhookUrl', {'webhook_url': 'https://other.example/hook'}, {}),
            ('webhookUrl', {'webhook_url': None}, {}),
            ('webhookUrl', {'problem': 'must use https'}, {}),
            ('webhookSecret', {}, {'webhookSecret': 'whsec_not-the-right-one'}),
        ]:
            with self.subTest(check=check, broken=broken):
                kept = {name: getattr(self.world, name) for name in broken}
                for name, value in broken.items():
                    setattr(self.world, name, value)
                body = self.connect(422, **sent)
                for name, value in kept.items():
                    setattr(self.world, name, value)
                self.assertFalse(body['saved'])
                self.assertEqual(self.failed_check(body), check)
                self.assertFalse(body['testing'])
                self.assertEqual(self.stored(), before)
                self.assertFalse(ApiToken.objects.exists())

    def test_a_busy_storefront_is_not_blamed_on_the_token(self):
        self.world.busy = True
        body = self.connect(422)
        self.assertEqual(self.failed_check(body), 'storefront')
        self.assertIn('Try again in a minute', json.dumps(body))

    def test_the_storefront_user_needs_its_rights(self):
        self.reader.groups.clear()
        body = self.connect(422)
        self.assertEqual(self.failed_check(body), 'reader')
        self.assertIn('change stock', json.dumps(body))

    def test_a_customer_in_another_currency_is_a_warning(self):
        from company.models import Company

        Company.objects.create(name='Abroad', is_customer=True, currency='USD')
        body = self.connect()
        self.assertEqual(next(c for c in body['checks'] if c['key'] == 'currency')['status'], 'warning')

    def test_only_superusers_set_it_up_and_nobody_reads_the_secrets(self):
        self.connect()
        self.assertEqual(self.client.get(f'{BASE}connection/').status_code, 405)
        for user in (self.staff, self.reader):
            self.client.force_login(user)
            for method, path in [('get', ''), ('get', 'status/'), ('post', 'connect/'), ('post', 'test/'),
                                 ('delete', 'connection/')]:
                self.assertEqual(getattr(self.client, method)(f'{BASE}{path}').status_code, 403, path)
            text = self.client.get(f'{BASE}summary/').content.decode()
            self.assertIn('CONNECTED', text)
            for secret in (KEY, SECRET):
                self.assertNotIn(secret, text)
        self.client.logout()
        for path in ('summary/', 'gateway/'):
            self.assertNotEqual(self.client.get(f'{BASE}{path}').status_code, 200)

    def test_a_connection_of_the_first_version_has_to_be_made_again(self):
        self.connect()
        old = {key: value for key, value in self.stored().items() if key != 'inventreeUrl'}
        store._write('CONNECTION', old)
        summary = self.client.get(f'{BASE}summary/').json()
        self.assertEqual((summary['state'], summary['removed'], summary['connection']), ('NOT_CONNECTED', True, None))
        self.assertEqual(self.connect()['state'], 'CONNECTED')

    def test_a_payment_is_asked_with_the_key_of_the_connection(self):
        self.connect()
        order = self.order()
        self.client.force_login(self.reader)
        answer = self.pay(order, callbackUrl='https://evil.example.com')
        self.assertEqual(answer, {'status': 202, 'body': {'id': 'p1', 'status': 'PENDING'}})
        sent = self.world.asked[-1]
        self.assertEqual((sent['json']['amount'], sent['key']), (5000, f'{order.reference}-MM1'))
        self.assertNotIn('callbackUrl', sent['json'])
        self.assertEqual(self.ask('GET', 'payments', query={'merchantReference': f'{order.reference}-MM1'}).json()['status'], 200)
        self.assertEqual(self.world.asked[-1]['params'], {'merchantReference': f'{order.reference}-MM1'})

    def test_only_what_an_order_owes_can_be_asked(self):
        self.connect()
        order, dollars, gone = self.order(), self.order(currency='USD'), self.order(status=40)
        for code, body in [
            ('ORDER_AMOUNT', self.pay(order, amount=5001)),
            ('ORDER_AMOUNT', self.pay(order, amount='5000')),
            ('ORDER_AMOUNT', self.pay(order, amount=True)),
            ('ORDER_CURRENCY', self.pay(dollars)),
            ('ORDER_CANCELLED', self.pay(gone)),
            ('ORDER_NOT_FOUND', self.pay(order, merchantReference='SO-1234567-MM1')),
            ('ORDER_NOT_FOUND', self.pay(order, merchantReference=order.reference)),
            ('ORDER_NOT_FOUND', self.ask('GET', 'payments', query={}).json()),
        ]:
            self.assertEqual(body['body']['code'], code)
        self.assertEqual(self.world.asked, [])

    def test_the_payer_only_comes_back_to_the_storefront(self):
        self.connect()
        order = self.order()
        base = {'amount': 5000, 'currency': 'UGX', 'merchantReference': f'{order.reference}-WEB1'}
        for page, ok in [(f'{SHOP}/sales/1?placed=x', True), ('https://evil.example.com/', False),
                         (f'{SHOP}.evil.example.com/', False), ('https://shop.example.com@evil.example.com/', False)]:
            answer = self.ask('POST', 'checkout-sessions', body={**base, 'returnUrl': page}).json()
            self.assertEqual(answer['status'] == 202, ok, page)

    def test_the_gateway_is_only_asked_what_people_may(self):
        self.connect()
        order = self.order()
        self.world.payment['merchantReference'] = f'{order.reference}-WEB1-1'
        refund = {'body': {'amount': 100}, 'key': 'refund-1'}
        for path in ('merchants', 'payments/p1', '../payments', 'webhooks/test', 'payments/a/b/refunds'):
            self.assertEqual(self.ask('POST', path).status_code, 400, path)
        self.assertEqual(self.ask('GET', 'capabilities', user=self.staff).status_code, 403)
        clerk = get_user_model().objects.create_user('till', password='x')
        group = Group.objects.create(name='till')
        rule = group.rule_sets.get(name='sales_order')
        rule.can_view = rule.can_change = True
        rule.save()
        clerk.groups.add(group)
        self.assertEqual(self.ask('GET', 'capabilities', user=clerk).json()['status'], 200)
        self.assertEqual(self.pay(order)['status'], 202)
        self.assertEqual(self.ask('GET', 'payments/p1/refunds').json()['status'], 200)
        asked = len(self.world.asked)
        self.assertEqual(self.ask('POST', 'payments/p1/refunds', **refund).status_code, 403)
        self.assertEqual(len(self.world.asked), asked)
        self.assertEqual(self.ask('POST', 'payments/p1/refunds', user=self.reader, **refund).json()['status'], 202)
        self.assertEqual((self.world.asked[-1]['key'], self.world.asked[-1]['json']), ('refund-1', {'amount': 100}))
        self.assertEqual(self.ask('POST', 'payments/p1/refunds', body={'amount': 100}).json()['status'], 422)
        # A payment another system took with the same merchant account.
        self.world.payment['merchantReference'] = 'invoice-7'
        self.assertEqual(self.ask('POST', 'payments/p1/refunds', **refund).json()['status'], 404)

    def test_without_a_connection_the_gateway_is_not_asked(self):
        self.assertEqual(self.ask('GET', 'capabilities').json()['state'], 'NOT_CONNECTED')
        self.connect()
        self.client.delete(f'{BASE}connection/')
        body = self.ask('GET', 'capabilities')
        self.assertEqual((body.status_code, body.json()['removed']), (409, True))

    def work(self):
        """What InvenTree's background worker would do now with the plugin's tasks. Returns how many."""
        from django_q.models import OrmQ

        tasks = [(row, row.task) for row in OrmQ.objects.all()]
        mine = [(row, task) for row, task in tasks if task['func'] == reports.REPORT]
        for row, task in mine:
            row.delete()
            reports.report(*task['args'], **task['kwargs'])
        return len(mine)

    def next_try(self):
        """Seconds until the plugin's next planned try, and its arguments. The plan is taken away, as when it runs."""
        from django_q.models import Schedule

        plan = Schedule.objects.get(func=reports.REPORT)
        plan.delete()
        self.assertEqual((plan.schedule_type, plan.repeats), (Schedule.ONCE, -1))
        return round((plan.next_run - reports.timezone.now()).total_seconds()), ast.literal_eval(plan.args)

    def report_of(self, reference, **more):
        return {'type': 'payment.successful', 'data': {'id': 'p1', 'merchantReference': reference, **more}}

    def test_a_reported_payment_reaches_the_storefront_with_a_token_that_is_gone_afterwards(self):
        self.connect()
        order = self.order()
        self.assertEqual(self.world.deliver(self.report_of(f'{order.reference}-QR1-2', checkoutSessionId='s1')), 200)
        # The gateway doesn't wait for the storefront.
        self.assertEqual(self.world.reported, [])
        self.assertEqual(self.work(), 1)
        sent = self.world.reported[-1]
        self.assertEqual((sent['server'], sent['session'], sent['as']), (HERE, 's1', 'storefront'))
        self.assertEqual(sent['reference'], f'{order.reference}-QR1-2')
        self.assertFalse(ApiToken.objects.exists())

    def test_a_report_that_could_not_be_recorded_is_sent_again(self):
        self.connect()
        order = self.order()
        self.world.recording = 503
        self.assertEqual(self.world.deliver(self.report_of(f'{order.reference}-MM1')), 200)
        self.work()
        waited = []
        for _ in reports.FAILED_GAPS:
            self.assertFalse(ApiToken.objects.exists())
            seconds, args = self.next_try()
            waited.append(seconds)
            reports.report(*args)
        self.assertEqual(waited, [60, 300, 1800, 7200, 21600, 43200])
        # Then it gives up, and says so in the log.
        self.assertEqual(len(self.world.reported), 7)
        with self.assertRaises(ObjectDoesNotExist):
            self.next_try()

    def test_a_paid_sale_that_is_not_finished_is_looked_at_again(self):
        self.connect()
        order = self.order()
        self.world.recording = 202
        self.world.deliver(self.report_of(f'{order.reference}-MM1'))
        self.work()
        seconds, args = self.next_try()
        self.assertEqual(seconds, 5)
        # A failure in between is counted by itself.
        self.world.recording = 503
        reports.report(*args)
        seconds, args = self.next_try()
        self.assertEqual(seconds, 60)
        self.world.recording = 202
        reports.report(*args)
        seconds, args = self.next_try()
        self.assertEqual(seconds, 60)
        self.world.recording = 200
        reports.report(*args)
        with self.assertRaises(ObjectDoesNotExist):
            self.next_try()

    def test_a_token_left_behind_is_deleted(self):
        self.connect()
        old = ApiToken.objects.create(user=self.reader, name=reports.TOKEN_NAME)
        ApiToken.objects.filter(pk=old.pk).update(created=reports.timezone.now() - reports.datetime.timedelta(hours=1))
        mine = ApiToken.objects.create(user=self.reader, name='their own')
        with reports.short_token(self.reader.pk):
            self.assertEqual(ApiToken.objects.count(), 2)
        self.assertEqual(list(ApiToken.objects.all()), [mine])

    def test_only_reports_the_gateway_signed_count(self):
        event = self.report_of('SO-1-MM1')
        self.assertEqual(self.world.deliver(event), 503)
        self.connect()
        order = self.order()
        event = self.report_of(f'{order.reference}-MM1')
        for wrong in ({'secret': 'whsec_other'}, {'at': time.time() - 400}, {'header': ''}, {'header': 't=x,v1=é'}):
            self.assertEqual(self.world.deliver(event, **wrong), 400, wrong)
        for ignored in (self.report_of('invoice-7'), self.report_of(None), {'type': 'refund.done', 'data': {}}):
            self.assertEqual(self.world.deliver(ignored), 200)
        self.assertEqual(self.work(), 0)
        self.assertEqual(self.world.reported, [])

    def test_while_new_details_are_tested_only_their_secret_counts_for_a_test(self):
        self.connect()
        order = self.order()
        store.begin({**self.stored(), 'id': 'new', 'webhookSecret': 'whsec_new-secret'})
        self.assertEqual(self.world.deliver({'type': 'webhook.test'}), 400)
        self.assertEqual(self.world.deliver({'type': 'webhook.test'}, secret='whsec_new-secret'), 200)
        self.assertEqual(self.world.deliver(self.report_of(f'{order.reference}-MM1'), secret='whsec_new-secret'), 400)
        self.assertEqual(self.world.deliver(self.report_of(f'{order.reference}-MM1')), 200)

    def test_inventrees_own_api_cannot_change_or_show_it(self):
        self.connect()
        stored = self.raw('CONNECTION').value
        for user in (self.staff, self.user):
            self.client.force_login(user)
            for value in ('', 'something else'):
                response = self.client.patch(f'/api/plugins/{SLUG}/settings/CONNECTION/', {'value': value}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
            self.assertNotIn(stored, self.client.get(f'/api/plugins/{SLUG}/settings/').content.decode())
        self.assertEqual(self.raw('CONNECTION').value, stored)

    def test_a_value_changed_in_the_database_locks_it(self):
        self.connect()
        for value in ('nonsense', '', self.raw('HISTORY').value):
            with self.subTest(value=value[:10]):
                good = self.raw('CONNECTION').value
                PluginSetting.objects.filter(pk=self.raw('CONNECTION').pk).update(value=value)
                self.assertEqual(self.status_now()['state'], 'LOCKED')
                self.assertIsNone(self.stored())
                self.assertEqual(self.ask('GET', 'capabilities').status_code, 409)
                PluginSetting.objects.filter(pk=self.raw('CONNECTION').pk).update(value=good)
        with override_settings(SECRET_KEY='another'):
            self.assertEqual(store.state()[0], 'LOCKED')
        # Entering everything again repairs it.
        PluginSetting.objects.filter(pk=self.raw('CONNECTION').pk).update(value='nonsense')
        self.assertEqual(self.connect()['state'], 'CONNECTED')

    def test_blank_secrets_are_kept_but_never_for_another_gateway(self):
        self.connect()
        body = self.connect(apiKey='', webhookSecret='')
        self.assertIn('Saved without changes', body['history'][0]['what'])
        calls = len(self.world.calls)
        body = self.connect(400, gatewayUrl='https://evil.example.com', apiKey='', webhookSecret='')
        self.assertEqual(set(body['errors']), {'apiKey', 'webhookSecret'})
        self.assertEqual(len(self.world.calls), calls)

    def test_wrong_details_are_named_by_field(self):
        body = self.connect(400, gatewayUrl='http://pay.example.com', storefrontUrl='shop', apiKey='abc',
                            webhookSecret='abc', reader='nobody', environment='', inventreeUrl='')
        self.assertEqual(set(body['errors']), {'gatewayUrl', 'storefrontUrl', 'apiKey', 'webhookSecret', 'reader',
                                               'environment', 'inventreeUrl'})

    def test_two_tests_do_not_run_at_once_and_an_abandoned_one_expires(self):
        store.begin({'id': 'other', 'reader': 0, 'webhookSecret': 'x'})
        self.connect(409)
        with mock.patch.object(store.time, 'time', return_value=store.time.time() + store.CANDIDATE_SECONDS + 1):
            self.assertIsNone(store.candidate())
            self.assertFalse(store.promote('other', {}, 'x', 'x'))
        store.end('other')
        self.connect()

    def test_removing_turns_payments_off(self):
        self.connect()
        self.assertEqual(self.client.delete(f'{BASE}connection/').status_code, 200)
        self.assertEqual(store.state(), ('NOT_CONNECTED', None, True))
        self.assertEqual(self.client.post(f'{BASE}test/').status_code, 409)

    def test_testing_again_changes_nothing(self):
        self.connect()
        self.assertTrue(self.client.post(f'{BASE}test/').json()['passed'])
        self.world.currencies = ['KES']
        body = self.client.post(f'{BASE}test/').json()
        self.assertFalse(body['passed'])
        self.assertEqual(body['state'], 'CONNECTED')

    def test_the_longest_details_and_history_fit(self):
        long = 'https://' + 'a' * 128 + '.org'
        user = get_user_model().objects.create_user('u' * 150, password='x')
        details = {'id': 'f' * 32, 'gatewayUrl': addresses.clean(long), 'apiKey': 'k' * 198, 'webhookSecret': 's' * 196,
                   'storefrontUrl': long, 'inventreeUrl': long, 'reader': user.pk, 'readerName': user.username}
        store.begin(details)
        for _ in range(12):
            store._log('b' * 150, 'c' * 200)
        self.assertTrue(store.promote('f' * 32, {'merchantCode': 'm' * 64, 'environment': 'LIVE',
                                                 'testedAt': 1, 'testedBy': 't' * 60}, 'b', 'c'))
        self.assertGreater(len(store.history()), 3)

    def test_the_page(self):
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('{{csrf}}', response.content.decode())

    def test_addresses(self):
        for good in ('https://a.example/', 'http://localhost:8080', 'http://192.168.1.5', 'https://a.example/shop'):
            self.assertFalse(addresses.clean(good).endswith('/'))
        for bad in ('', 'a.example', 'http://a.example', 'https://u:p@a.example', 'https://a.example?x=1',
                    'ftp://a.example', 'https://' + 'a' * 129 + '.org', 'https://a.example:x', 'https://a b.example', 'http://8.8.8.8'):
            with self.assertRaises(ValueError, msg=bad):
                addresses.clean(bad)
        self.assertTrue(addresses.same('https://A.example:443/x/', 'https://a.example/x'))
        self.assertFalse(addresses.same('https://a.example/x', 'http://a.example/x'))
