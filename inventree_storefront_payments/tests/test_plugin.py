"""Run inside InvenTree: see README.md, Development."""

import contextvars
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings

from common.settings import set_global_setting
from InvenTree.unit_test import InvenTreeAPITestCase
from plugin.models import PluginSetting
from plugin.registry import registry
from users.models import ApiToken

from inventree_storefront_payments import addresses, checks, remote, store
from inventree_storefront_payments.plugin import SLUG

BASE = f'/plugin/{SLUG}/'
KEY = 'mk_test_abcdefgh1234'
SECRET = 'whsec_abcdefgh5678'
SHOP = 'https://shop.example.com'


class World:
    """A gateway and a storefront that work, until a test breaks something."""

    def __init__(self, case):
        self.case = case
        self.environment = 'TEST'
        self.currencies = ['UGX']
        self.key = KEY
        self.secret = SECRET
        self.available = True
        self.webhook_url = f'{SHOP}/api/sales/payments/webhook'
        self.problem = None
        self.calls = []
        self.storefront_token = case.reader_token
        self.busy = False

    def __call__(self, method, url, headers=None, json=None, **kwargs):
        self.calls.append((method, url))
        assert kwargs['allow_redirects'] is False
        if url.startswith(SHOP):
            return self.storefront(json)
        if headers['Authorization'] != f'Bearer {self.key}':
            return self.answer(401, {})
        if url.endswith('/capabilities'):
            limits = [{'currency': c, 'minAmount': 500, 'maxAmount': 5000000} for c in self.currencies]
            return self.answer(200, {
                'merchantCode': 'shop', 'environment': self.environment, 'currencies': self.currencies,
                'paymentMethods': [{'method': 'MOBILE_MONEY', 'available': self.available, 'limits': limits,
                                    'unavailableReason': None if self.available else 'No network'}],
                'webhook': {'url': self.webhook_url, 'state': 'UNTESTED', 'problem': self.problem},
            })
        if url.endswith('/webhooks/test'):
            return self.answer(202, {'webhookId': 'w1'})
        read = self.read_connection()
        # During a test, only the new secret counts for a test webhook: the old one would hide a wrong new one.
        used = read['candidate'] or read['connection']
        ok = bool(used) and used['webhookSecret'] == self.secret
        return self.answer(200, {'status': 'DELIVERED' if ok else 'PENDING', 'attempts': 1,
                                 'lastResponseCode': 200 if ok else 400})

    def read_connection(self):
        """As the storefront does, with its own token."""
        # In a context of its own: this request can come in the middle of another.
        response = contextvars.copy_context().run(
            self.case.client_class().get, f'{BASE}connection/', HTTP_AUTHORIZATION=f'Token {self.storefront_token}', secure=True)
        return response.json() if response.status_code == 200 else {'connection': None, 'candidate': None}

    def storefront(self, body):
        if self.busy:
            return self.answer(429, {})
        read = self.read_connection()
        for part in (read['candidate'], read['connection']):
            if part and part['id'] == body['id']:
                return self.answer(200, {'proof': remote.proof(part['webhookSecret'], body['id'], body['nonce'])})
        return self.answer(503, {})

    @staticmethod
    def answer(status, body):
        response = mock.Mock(status_code=status)
        response.json.return_value = body
        return response


@override_settings(PLUGIN_TESTING_SETUP=True)
class PluginTest(InvenTreeAPITestCase):
    """The whole plugin through its addresses."""

    superuser = True

    def setUp(self):
        super().setUp()
        set_global_setting('ENABLE_PLUGINS_URL', True)
        registry.set_plugin_state(SLUG, True)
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
        token = ApiToken.objects.create(user=self.reader, name='storefront')
        # Newer InvenTree keeps only a digest; the whole token is known just once.
        self.reader_token = token.token if getattr(token, 'token_version', 1) == 2 else token.key
        self.staff = users.create_user('clerk', password='x', is_staff=True)
        self.world = World(self)
        for patch in (mock.patch.object(remote.requests, 'request', self.world),
                      mock.patch.object(checks, 'WEBHOOK_WAIT_SECONDS', 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def details(self, **changed):
        return {'gatewayUrl': 'https://pay.example.com', 'apiKey': KEY, 'webhookSecret': SECRET, 'storefrontUrl': SHOP,
                'reader': 'storefront', 'environment': 'TEST', **changed}

    def connect(self, expected=200, **changed):
        response = self.client.post(f'{BASE}connect/', self.details(**changed), format='json')
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def status_now(self):
        return self.client.get(f'{BASE}status/').json()

    def failed_check(self, body):
        return next(check['key'] for check in body['checks'] if check['status'] == 'failed')

    def raw(self, key):
        return PluginSetting.objects.get(plugin=registry.get_plugin_config(SLUG), key=key)

    def test_a_good_connection_is_saved_encrypted_and_read_by_the_storefront(self):
        body = self.connect()
        self.assertTrue(body['saved'])
        self.assertEqual({c['status'] for c in body['checks']}, {'passed'})
        self.assertEqual(body['state'], 'CONNECTED')
        self.assertFalse(body['testing'])
        for text in (json.dumps(body), json.dumps(self.status_now()), *(s.value for s in PluginSetting.objects.all())):
            self.assertNotIn(KEY, text)
            self.assertNotIn(SECRET, text)
        read = self.world.read_connection()
        self.assertEqual((read['connection']['apiKey'], read['connection']['webhookSecret']), (KEY, SECRET))
        self.assertIsNone(read['candidate'])

    def test_each_failing_check_leaves_the_connection_in_use(self):
        self.connect()
        before = self.world.read_connection()
        for check, broken, sent in [
            ('gateway', {'key': 'other'}, {}),
            ('environment', {'environment': 'LIVE'}, {}),
            ('currency', {'currencies': ['KES']}, {}),
            ('methods', {'available': False}, {}),
            ('storefront', {'storefront_token': 'inv-wrong'}, {}),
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
                self.assertEqual(self.world.read_connection(), before)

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

    def test_only_superusers_set_it_up_and_only_the_storefront_user_reads_it(self):
        self.connect()
        # The superuser is not the reader, and a session is not a token.
        self.assertEqual(self.client.get(f'{BASE}connection/', secure=True).status_code, 403)
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(f'{BASE}connection/', secure=True).status_code, 403)
        for user in (self.staff, self.reader):
            self.client.force_login(user)
            for method, path in [('get', ''), ('get', 'status/'), ('post', 'connect/'), ('post', 'test/'),
                                 ('delete', 'connection/')]:
                self.assertEqual(getattr(self.client, method)(f'{BASE}{path}').status_code, 403, path)
        self.client.logout()
        self.assertIn(self.client.get(f'{BASE}connection/', secure=True).status_code, (401, 403))

    def test_the_connection_is_not_sent_over_http(self):
        self.connect()
        auth = {'HTTP_AUTHORIZATION': f'Token {self.reader_token}'}
        client = self.client_class()
        with override_settings(ALLOWED_HOSTS=['*']):
            self.assertEqual(client.get(f'{BASE}connection/', HTTP_HOST='inventree.example.com', **auth).status_code, 403)
            self.assertEqual(client.get(f'{BASE}connection/', HTTP_HOST='inventree-server:8000', **auth).status_code, 200)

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
                self.assertIsNone(self.world.read_connection()['connection'])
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
                            webhookSecret='abc', reader='nobody', environment='', accountName='A b')
        self.assertEqual(set(body['errors']), {'gatewayUrl', 'storefrontUrl', 'apiKey', 'webhookSecret', 'reader',
                                               'environment', 'accountName'})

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
        read = self.world.read_connection()
        self.assertEqual((read['state'], read['removed'], read['connection']), ('NOT_CONNECTED', True, None))
        self.assertEqual(self.client.post(f'{BASE}test/').status_code, 409)

    def test_testing_again_changes_nothing(self):
        self.connect()
        self.assertTrue(self.client.post(f'{BASE}test/').json()['passed'])
        self.world.currencies = ['KES']
        body = self.client.post(f'{BASE}test/').json()
        self.assertFalse(body['passed'])
        self.assertEqual(body['state'], 'CONNECTED')

    def test_the_longest_details_and_history_fit(self):
        long = 'https://' + 'a' * 187 + '.org'
        user = get_user_model().objects.create_user('u' * 150, password='x')
        details = {'id': 'f' * 32, 'gatewayUrl': long, 'apiKey': 'k' * 198, 'webhookSecret': 's' * 196,
                   'storefrontUrl': long, 'accountName': 'n' * 40, 'reader': user.pk, 'readerName': user.username}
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
                    'ftp://a.example', 'https://a.example:x', 'https://a b.example', 'http://8.8.8.8'):
            with self.assertRaises(ValueError, msg=bad):
                addresses.clean(bad)
        self.assertTrue(addresses.same('https://A.example:443/x/', 'https://a.example/x'))
        self.assertFalse(addresses.same('https://a.example/x', 'http://a.example/x'))
