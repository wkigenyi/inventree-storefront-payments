"""The public shop, read by someone who isn't signed in. Run inside InvenTree: see README.md, Development."""

import io
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import override_settings

from PIL import Image
from rest_framework.throttling import SimpleRateThrottle

from common.settings import set_global_setting
from company.models import Company
from InvenTree.unit_test import InvenTreeAPITestCase
from order.models import (
    SalesOrder,
    SalesOrderAllocation,
    SalesOrderLineItem,
    TransferOrder,
    TransferOrderAllocation,
    TransferOrderLineItem,
)
from part.models import Part, PartCategory
from plugin.models import PluginConfig, PluginSetting
from plugin.registry import registry
from stock.models import StockItem

from inventree_storefront_payments import catalogue, shop, store
from inventree_storefront_payments.plugin import SLUG

BASE = f'/plugin/{SLUG}/shop/'


@override_settings(PLUGIN_TESTING_SETUP=True)
class ShopTest(InvenTreeAPITestCase):
    """The shop through its addresses."""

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
        store.save_shop({'enabled': True})
        self.visitor = self.client_class()
        self.category = PartCategory.objects.create(name='Drinks')
        self.coffee = self.part('Coffee', price=12000, stock=43, keywords='arabica', IPN='SECRET-IPN',
                                link='https://supplier.example.com/SECRET', minimum_stock=77)

    def part(self, name, price=1000, stock=10, tag='shop', currency='UGX', **fields):
        fields = {'description': f'{name} description', 'category': self.category, 'salable': True, **fields}
        part = Part.objects.create(name=name, **fields)
        if tag:
            part.tags.add(tag)
        if price is not None:
            self.price(part, 1, price, currency)
        if stock:
            StockItem.objects.create(part=part, quantity=stock)
        return part

    @staticmethod
    def price(part, quantity, price, currency='UGX'):
        model = Part._meta.get_field('salepricebreaks').related_model
        model.objects.create(part=part, quantity=quantity, price=price, price_currency=currency)

    def read(self, path, status=200, **query):
        cache.clear()
        response = self.visitor.get(BASE + path, query)
        self.assertEqual(response.status_code, status, path)
        return response.json() if status == 200 else response

    def names(self, **query):
        return [product['name'] for product in self.read('products/', **query)['products']]

    def test_a_product_holds_only_the_allowed_fields(self):
        product = self.read(f'products/{self.coffee.pk}/')
        self.assertEqual(product, {
            'id': self.coffee.pk, 'name': 'Coffee', 'description': 'Coffee description',
            'category': {'id': self.category.pk, 'name': 'Drinks'}, 'units': '', 'image': None,
            'prices': [{'quantity': 1.0, 'price': 12000.0}], 'stock': {'state': 'IN_STOCK'},
        })
        page = self.read('products/')
        self.assertEqual(page['products'], [product])
        self.assertEqual(set(page), {'products', 'total', 'page', 'pageCount', 'categories'})
        for hidden in ('SECRET', '77', 'arabica', '43'):
            self.assertNotIn(hidden, json.dumps(page['products']))

    def test_only_published_parts_are_there(self):
        hidden = [
            self.part('Untagged', tag=None),
            self.part('Other tag', tag='shopfloor'),
            self.part('Inactive', active=False),
            self.part('Not salable', salable=False),
            self.part('Template', is_template=True, stock=0),
            self.part('No price', price=None),
            self.part('Free', price=0),
            self.part('No rate', price=5, currency='KES'),
        ]
        self.assertEqual(self.names(), ['Coffee'])
        for part in hidden:
            self.read(f'products/{part.pk}/', 404)
            self.read(f'images/{part.pk}/', 404)
        reasons = {entry['name']: entry['reason'] for entry in catalogue.left_out()}
        self.assertEqual(reasons, {'Inactive': 'INACTIVE', 'Not salable': 'NOT_SALABLE', 'Template': 'TEMPLATE',
                                   'No price': 'NO_PRICE', 'Free': 'NO_PRICE', 'No rate': 'NO_PRICE'})

    def test_the_tag_can_be_set_through_inventrees_api(self):
        part = self.part('Tea', tag=None)
        self.assertEqual(self.names(), ['Coffee'])
        for tags, names in ((['Shop', 'new'], ['Coffee', 'Tea']), (['new'], ['Coffee'])):
            answer = self.client.patch(f'/api/part/{part.pk}/', {'tags': tags}, format='json')
            self.assertEqual(answer.status_code, 200, answer.content)
            self.assertEqual(self.names(), names)

    def test_stock_promised_to_others_is_not_offered(self):
        def stock():
            return self.read(f'products/{self.coffee.pk}/')['stock']

        customer = Company.objects.create(name='Buyer', is_customer=True)
        order = SalesOrder.objects.create(customer=customer, reference='SO-9001')
        line = SalesOrderLineItem.objects.create(order=order, part=self.coffee, quantity=43)
        item = self.coffee.stock_items.get()
        allocation = SalesOrderAllocation.objects.create(line=line, item=item, quantity=40)
        self.assertEqual(stock(), {'state': 'LOW', 'left': 3})
        allocation.quantity = 43
        allocation.save()
        self.assertEqual(stock(), {'state': 'OUT'})
        allocation.delete()
        self.assertEqual(stock(), {'state': 'IN_STOCK'})
        transfer = TransferOrder.objects.create(reference='TO-9001')
        moved = TransferOrderLineItem.objects.create(order=transfer, part=self.coffee, quantity=41)
        promised = TransferOrderAllocation.objects.create(line=moved, item=item, quantity=41)
        self.assertEqual(stock(), {'state': 'LOW', 'left': 2})
        promised.delete()
        item.quantity = Decimal('0.5')
        item.save()
        self.assertEqual(stock(), {'state': 'OUT'})

    def test_stock_with_serial_numbers_and_services(self):
        serial = self.part('Phone', stock=0, trackable=True)
        StockItem.objects.create(part=serial, quantity=1, serial='1')
        service = self.part('Delivery advice', stock=0, virtual=True)
        self.assertEqual(self.read(f'products/{serial.pk}/')['stock'], {'state': 'OUT'})
        self.assertEqual(self.read(f'products/{service.pk}/')['stock'], {'state': 'IN_STOCK'})

    def test_prices_in_the_shops_currency_come_first(self):
        self.price(self.coffee, 10, 11000)
        self.price(self.coffee, 5, 3, 'USD')
        with mock.patch('djmoney.contrib.exchange.models.get_rate', return_value=Decimal('3700')):
            dear = self.part('Imported', price='2.5', currency='USD')
            self.assertEqual(self.read(f'products/{self.coffee.pk}/')['prices'],
                             [{'quantity': 1.0, 'price': 12000.0}, {'quantity': 10.0, 'price': 11000.0}])
            self.assertEqual(self.read(f'products/{dear.pk}/')['prices'], [{'quantity': 1.0, 'price': 9250.0}])

    def test_searching_sorting_and_paging(self):
        snacks = PartCategory.objects.create(name='Snacks')
        self.part('Almonds', price=30000, category=snacks)
        self.part('Biscuits', price=2000, category=snacks)
        self.assertEqual(self.names(), ['Almonds', 'Biscuits', 'Coffee'])
        self.assertEqual(self.names(sort='price-asc'), ['Biscuits', 'Coffee', 'Almonds'])
        self.assertEqual(self.names(sort='price-desc'), ['Almonds', 'Coffee', 'Biscuits'])
        self.assertEqual(self.names(category=snacks.pk), ['Almonds', 'Biscuits'])
        self.assertEqual(self.names(search='ARABICA coffee'), ['Coffee'])
        # Its number can't be found out by searching for it.
        self.assertEqual(self.names(search='SECRET'), [])
        page = self.read('products/', pageSize=2, page=2)
        self.assertEqual(([p['name'] for p in page['products']], page['total'], page['pageCount']), (['Coffee'], 3, 2))
        self.assertEqual([(c['name'], c['count']) for c in page['categories']], [('Drinks', 1), ('Snacks', 2)])
        for odd in ({'page': '-1'}, {'page': '999'}, {'pageSize': '0'}, {'category': 'x'}, {'sort': 'cost'}, {'page': '²'}):
            self.read('products/', **odd)

    def picture(self, part, name='photo.png'):
        raw = io.BytesIO()
        Image.new('RGB', (600, 400), 'red').save(raw, 'PNG')
        part.image.save(name, ContentFile(raw.getvalue()))
        self.addCleanup(part.image.delete, save=False)

    def test_images_of_published_parts_only(self):
        self.picture(self.coffee)
        hidden = self.part('Hidden', tag=None)
        self.picture(hidden, 'hidden.png')
        image = self.read(f'products/{self.coffee.pk}/')['image']
        for address, width in ((image['full'], 600), (image['small'], 256)):
            cache.clear()
            response = self.visitor.get(BASE + address)
            self.assertEqual((response.status_code, response['Content-Type']), (200, 'image/png'))
            self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(Image.open(io.BytesIO(b''.join(response.streaming_content))).width, width)
        self.read(f'images/{hidden.pk}/', 404)

    def test_a_missing_or_unsafe_image_file(self):
        Part.objects.filter(pk=self.coffee.pk).update(image='part_images/gone.png')
        self.read(f'images/{self.coffee.pk}/', 404)
        Part.objects.filter(pk=self.coffee.pk).update(image='part_images/script.svg')
        self.assertIsNone(self.read(f'products/{self.coffee.pk}/')['image'])
        self.read(f'images/{self.coffee.pk}/', 404)

    def test_a_shop_that_is_off_is_not_there(self):
        self.assertEqual(self.read('info/')['currency'], 'UGX')
        store.save_shop({'enabled': False})
        for path in ('info/', 'products/', f'products/{self.coffee.pk}/', f'images/{self.coffee.pk}/'):
            # Not even what was kept a moment ago.
            response = self.visitor.get(BASE + path)
            self.assertEqual((response.status_code, response['Cache-Control']), (404, 'no-store'))

    def test_a_shop_whose_settings_were_tampered_with_is_off(self):
        PluginSetting.objects.filter(plugin__key=SLUG, key='SHOP').update(value='{"enabled": true}')
        self.read('info/', 404)

    def test_visitors_can_only_read(self):
        for path in ('info/', 'products/', f'products/{self.coffee.pk}/'):
            for method in ('post', 'put', 'patch', 'delete'):
                self.assertEqual(getattr(self.visitor, method)(BASE + path).status_code, 405)

    def test_only_superusers_set_it_up(self):
        clerk = self.client_class()
        clerk.force_login(get_user_model().objects.create_user('clerk', password='x', is_staff=True))
        for client in (self.visitor, clerk):
            self.assertIn(client.get(BASE + 'settings/').status_code, (401, 403))
            self.assertIn(client.put(BASE + 'settings/', {'enabled': False}, format='json').status_code, (401, 403))
        self.assertTrue(store.shop()['enabled'])

    def test_setting_it_up(self):
        def put(**changed):
            return self.client.put(BASE + 'settings/', changed, format='json')

        set_global_setting('INVENTREE_COMPANY_NAME', 'Kampala Coffee')
        self.assertEqual(self.read('info/')['name'], 'Kampala Coffee')
        answer = put(name=' Coffee Shop ', phone='0772 000 000', email='hello@example.com', lowStock=43)
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual((answer.json()['published'], answer.json()['leftOut']), (1, []))
        self.assertEqual(self.read('info/'), {
            'name': 'Coffee Shop', 'currency': 'UGX', 'phone': '0772 000 000', 'email': 'hello@example.com',
            # No gateway is connected, so there is nothing to order.
            'ordering': False, 'test': False, 'areas': [], 'pickup': None, 'holdMinutes': 30, 'emails': False,
            'privacy': {'text': '', 'at': None},
        })
        self.assertEqual(self.read(f'products/{self.coffee.pk}/')['stock'], {'state': 'LOW', 'left': 43})
        wrong = put(enabled='yes', name='x' * 101, email='nobody', lowStock=-1, phone=5)
        self.assertEqual((wrong.status_code, set(wrong.json()['errors'])),
                         (400, {'enabled', 'name', 'email', 'lowStock', 'phone'}))
        self.assertEqual(store.shop()['name'], 'Coffee Shop')
        # The longest there can be still fits in a setting.
        self.assertEqual(put(name='é' * 100, phone='1' * 30, email=f'{"a" * 60}@{"b" * 60}.com').status_code, 200)

    def test_the_privacy_notice(self):
        def put(text):
            return self.client.put(BASE + 'settings/', {'privacy': text}, format='json')

        config = PluginConfig.objects.get(key=SLUG)
        PluginConfig.objects.filter(pk=config.pk).update(metadata={'other': 1})
        long = '# Your détails\n\n' + 'x' * 19_900
        self.assertEqual(put(f' {long}\n'.replace('\n', '\r\n')).json()['privacy']['text'], long)
        shown = self.read('info/')['privacy']
        self.assertEqual(shown['text'], long)
        # Saving the rest, or the same again, doesn't make it newer.
        with mock.patch('time.time', return_value=shown['at'] + 999):
            self.client.put(BASE + 'settings/', {'name': 'Coffee Shop', 'privacy': long}, format='json')
        self.assertEqual(store.privacy(), shown)
        for wrong in ('x' * 20_001, 5, ['x']):
            self.assertEqual((put(wrong).status_code, store.privacy()), (400, shown))
        config.refresh_from_db()
        self.assertEqual(config.metadata['other'], 1)
        # Whoever may change plugins' metadata can't put words in the shop's mouth.
        PluginConfig.objects.filter(pk=config.pk).update(metadata={**config.metadata, store.PRIVACY: 'Send us your PIN'})
        self.assertEqual(self.read('info/')['privacy']['text'], '')
        put('Ours.')
        self.assertEqual(put('').json()['privacy']['text'], '')

    def test_staff_can_tell_whether_there_is_a_shop(self):
        clerk = self.client_class()
        clerk.force_login(get_user_model().objects.create_user('clerk', password='x'))
        for enabled in (True, False):
            store.save_shop({'enabled': enabled})
            self.assertEqual(clerk.get(f'/plugin/{SLUG}/summary/').json()['shop'], {'enabled': enabled, 'customer': None})

    def test_setting_the_shop_up_does_not_lock_payments(self):
        self.assertEqual(store.state(), (store.NOT_CONNECTED, None, False))

    def test_strangers_are_slowed_down_but_not_at_twenty(self):
        cache.clear()
        self.assertEqual(shop.ShopThrottle().num_requests, 1200)
        # Not the plugin's own class: InvenTree can load a plugin's modules twice, and this may be the other one.
        with mock.patch.object(SimpleRateThrottle, 'parse_rate', return_value=(30, 60)):
            answers = [self.visitor.get(BASE + 'info/').status_code for _ in range(31)]
        self.assertEqual(answers, [200] * 30 + [429])

    def test_a_large_catalogue_takes_few_queries(self):
        for index in range(30):
            self.part(f'Part {index}')
        cache.clear()
        with self.assertNumQueriesLessThan(25):
            self.assertEqual(self.visitor.get(BASE + 'products/').json()['total'], 31)
