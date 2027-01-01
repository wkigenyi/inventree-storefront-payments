"""The public shop's addresses, under shop/. Anyone can read the catalogue; superusers set the shop up."""

import hashlib
import hmac
import logging
import re
import secrets
import time
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import FileResponse, Http404

from rest_framework.exceptions import PermissionDenied
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from . import catalogue, mails, orders, store
from .addresses import clean
from .remote import Failed
from .views import PluginView

logger = logging.getLogger('inventree')

LENGTHS = {'name': 100, 'phone': 30, 'email': 254}
MAX_LOW_STOCK = 100
MAX_PRIVACY = 20_000
# From, to.
NUMBERS = {'holdMinutes': (10, 180), 'perVisitor': (1, 100), 'perPhone': (1, 100), 'perShop': (1, 1000)}
MAX_AREAS = 30
MAX_FEE = 10_000_000


class ShopThrottle(AnonRateThrottle):
    """InvenTree allows strangers 20 requests a minute. All shoppers come from the shop's one address."""

    scope = 'storefront-payments-shop'
    rate = '1200/minute'


class ShopView(APIView):
    """Public, and as if it didn't exist while the shop is off. Never knows who asks."""

    authentication_classes = []
    permission_classes = []
    throttle_classes = [ShopThrottle]
    renderer_classes = [JSONRenderer]
    keep_seconds = catalogue.CACHE_SECONDS

    def initial(self, request, *args, **kwargs):
        """Asked from the database every time, so a shop that is switched off is gone at once."""
        super().initial(request, *args, **kwargs)
        self.shop = store.shop()
        if not self.shop['enabled']:
            raise Http404

    def finalize_response(self, request, response, *args, **kwargs):
        """Only good answers may be kept."""
        response = super().finalize_response(request, response, *args, **kwargs)
        good = response.status_code == 200
        response['Cache-Control'] = f'public, max-age={self.keep_seconds}' if good and self.keep_seconds else 'no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class InfoView(ShopView):
    """Who sells here."""

    def get(self, request):
        """The shop's name and how to reach it."""
        ordering = not orders.ready()
        checkout = store.checkout()
        return Response({
            'name': shop_name(self.shop),
            'currency': catalogue.currency(),
            'phone': self.shop['phone'],
            'email': self.shop['email'],
            'ordering': ordering,
            # Whether paying moves real money.
            'test': ordering and store.state()[1]['environment'] != 'LIVE',
            'areas': store.areas() if ordering else [],
            'pickup': {'place': checkout['pickupPlace']} if ordering and checkout['pickup'] else None,
            'holdMinutes': checkout['holdMinutes'],
            # Whether buyers who give an address hear about their order.
            'emails': ordering and mails.sending(),
            # What buyers are told about their details. Without a text the shop shows its own.
            'privacy': store.privacy(),
        })


class ProductsView(ShopView):
    """The catalogue, a page at a time."""

    def get(self, request):
        """`?search=&category=&sort=&page=&pageSize=`. What makes no sense is ignored."""
        query = request.query_params
        sort = query.get('sort')
        return Response(catalogue.browse(
            search=query.get('search', '')[:100],
            category=number(query.get('category'), None),
            sort=sort if sort in catalogue.SORTS else 'name',
            page=number(query.get('page'), 1),
            size=min(max(1, number(query.get('pageSize'), catalogue.PAGE_SIZE)), catalogue.MAX_PAGE_SIZE),
            low=self.shop['lowStock'],
        ))


class ProductView(ShopView):
    """One product."""

    def get(self, request, product):
        """404 for a part that isn't published, as for one that doesn't exist."""
        found = catalogue.find(product)
        if found is None:
            raise Http404
        return Response(catalogue.public(found, self.shop['lowStock']))


class ImageView(ShopView):
    """A product's main image. InvenTree shows its media only to people who are signed in."""

    keep_seconds = 3600

    def get(self, request, product):
        """`?size=small` for 256 pixels. Nothing in the address names a file."""
        found = catalogue.find(product)
        image = catalogue.image_file(found, request.query_params.get('size') == 'small') if found else None
        if image is None:
            raise Http404
        file, content_type = image
        return FileResponse(file, content_type=content_type)


class KeyedView(ShopView):
    """For the shop's own server, which sends the shop key. Nothing here may be kept."""

    keep_seconds = None

    def initial(self, request, *args, **kwargs):
        """The key proves that the visitor's address comes from the shop, and not from anyone's script."""
        super().initial(request, *args, **kwargs)
        expected = store.checkout()['keyHash']
        if not expected or not hmac.compare_digest(hashed(request.headers.get('X-Shop-Key') or ''), expected):
            raise PermissionDenied('This needs the shop key.')

    def handle_exception(self, exc):
        """What the buyer is told when it can't be done."""
        # By name: InvenTree can load a plugin's modules twice, and this may be the other one's.
        kind = type(exc).__name__
        if kind == 'Refused':
            return Response(plain(exc.answer), status=exc.status)
        if kind == 'Failed':
            logger.warning('Storefront payments: online shop: %s', exc)
            return Response({'detail': "The payment service didn't answer. Try again in a minute."}, status=502)
        return super().handle_exception(exc)


class QuoteView(KeyedView):
    """What a cart costs, with delivery."""

    def post(self, request):
        """`{items: [{product, quantity}], area}`, where no area means pickup."""
        details, errors = read_order(request.data, only_cart=True)
        if errors:
            return Response({'errors': errors}, status=400)
        return Response(plain(orders.quote(details['items'], details['delivery'])))


class OrdersView(KeyedView):
    """Where orders are placed."""

    def post(self, request):
        """Places an order and asks for its payment page. The same `checkout` gives the same order."""
        if orders.ready():
            raise orders.Refused(503, detail="The shop can't take orders right now.")
        details, errors = read_order(request.data)
        if errors:
            return Response({'errors': errors}, status=400)
        order, token = orders.place(details)
        url = detail = None
        try:
            url = orders.pay(order.pk)
        except orders.Refused as refused:
            if refused.status == 422:
                raise
            # Sent again after it was paid, or ran out: the order says so.
            detail = refused.answer['detail']
        except Failed as failed:
            # The order stands and can be paid from its own page.
            logger.warning('Storefront payments: no payment page for %s yet: %s', order.reference, failed)
            detail = "The payment service didn't answer. Try again in a minute."
        return Response({'token': token, 'reference': order.reference, 'pay': url, 'detail': detail}, status=201)


class OrderView(KeyedView):
    """An order, for whoever has its link."""

    def get(self, request, token):
        """Asks the gateway whether it is paid: that the buyer came back from there proves nothing."""
        return Response(plain(orders.show(found_order(token))))


class PayView(KeyedView):
    """The payment page of an order, again or anew."""

    def post(self, request, token):
        """`{pay}`: where to send the buyer."""
        return Response({'pay': orders.pay(found_order(token).pk)})


class ShopKeyView(PluginView):
    """The secret between this plugin and the shop's server."""

    def post(self, request):
        """Makes a new one, shown this once. The old one stops working."""
        key = f'shop_{secrets.token_urlsafe(32)}'
        store.save_checkout({'keyHash': hashed(key), 'keyAt': int(time.time())})
        logger.info('Storefront payments: new online shop key made by user %s', request.user.pk)
        return Response({'key': key, **describe()})


class ShopSettingsView(PluginView):
    """How the shop is set up. Superusers only."""

    def get(self, request):
        """The settings, and the tagged parts that shoppers don't see."""
        return Response(describe())

    def put(self, request):
        """Changes what is sent, and leaves the rest."""
        changed, errors = read_settings(request.data)
        checkout, areas, more = read_checkout(request.data)
        privacy = request.data.get('privacy') if isinstance(request.data, dict) else None
        if privacy is not None:
            privacy = privacy.replace('\r\n', '\n').strip() if isinstance(privacy, str) else None
            if privacy is None or len(privacy) > MAX_PRIVACY:
                errors['privacy'] = f'Enter at most {MAX_PRIVACY:,} characters.'
        if errors or more:
            return Response({'saved': False, 'errors': {**errors, **more}}, status=400)
        try:
            with store.exclusive():
                store.save_shop({**changed, 'changedAt': int(time.time()), 'changedBy': request.user.username[:60]})
                if checkout:
                    store.save_checkout(checkout)
                if areas is not None:
                    store.save_areas(areas)
                if privacy is not None:
                    store.save_privacy(privacy)
        except store.TooLong:
            return Response({'saved': False, 'errors': {'areas': 'These are too many, or their names too long.'}}, status=400)
        logger.info('Storefront payments: online shop settings changed by user %s', request.user.pk)
        return Response({'saved': True, **describe()})


def describe():
    """The shop for those who run it."""
    return {
        'shop': store.shop(),
        'nameShown': shop_name(store.shop()),
        'currency': catalogue.currency(),
        'tag': catalogue.TAG,
        'published': len(catalogue.everything()),
        'leftOut': catalogue.left_out(),
        'checkout': {
            **{name: value for name, value in store.checkout().items() if name not in ('keyHash', 'customer')},
            'hasKey': bool(store.checkout()['keyHash']),
        },
        'areas': store.areas(),
        'privacy': store.privacy(),
        # Whether InvenTree itself can send mail.
        'mail': mails.configured(),
        # Why orders can't be placed. Empty when they can.
        'missing': orders.ready(),
    }


def shop_name(shop):
    """The name entered, otherwise InvenTree's company name."""
    from common.settings import get_global_setting

    return shop['name'] or get_global_setting('INVENTREE_COMPANY_NAME') or 'Shop'


def number(value, otherwise):
    """A whole number from an address, or `otherwise`."""
    return int(value) if value and value.isascii() and value.isdigit() and len(value) < 10 else otherwise


def read_settings(data):
    """(what to change, errors by field)."""
    data = data if isinstance(data, dict) else {}
    changed, errors = {}, {}
    if 'enabled' in data:
        if isinstance(data['enabled'], bool):
            changed['enabled'] = data['enabled']
        else:
            errors['enabled'] = 'Choose on or off.'
    for name, length in LENGTHS.items():
        if name not in data:
            continue
        value = data[name].strip() if isinstance(data[name], str) else None
        if value is None or len(value) > length:
            errors[name] = f'Enter at most {length} characters.'
            continue
        if name == 'email' and value:
            try:
                validate_email(value)
            except ValidationError:
                errors[name] = 'Enter an email address.'
                continue
        changed[name] = value
    if 'lowStock' in data:
        low = data['lowStock']
        if isinstance(low, int) and not isinstance(low, bool) and 0 <= low <= MAX_LOW_STOCK:
            changed['lowStock'] = low
        else:
            errors['lowStock'] = f'Enter a whole number from 0 to {MAX_LOW_STOCK}.'
    return changed, errors


def read_checkout(data):
    """(what to change of how orders are taken, the delivery areas or None, errors by field)."""
    data = data if isinstance(data, dict) else {}
    changed, areas, errors = {}, None, {}
    if 'address' in data:
        try:
            changed['address'] = clean(data['address']) if data['address'] else ''
        except (ValueError, AttributeError) as error:
            errors['address'] = str(error)
    for name, (least, most) in NUMBERS.items():
        if name in data:
            if whole(data[name], least, most):
                changed[name] = data[name]
            else:
                errors[name] = f'Enter a whole number from {least} to {most}.'
    for name in ('pickup', 'emails'):
        if name not in data:
            continue
        if isinstance(data[name], bool):
            changed[name] = data[name]
        else:
            errors[name] = 'Choose yes or no.'
    if 'pickupPlace' in data:
        place = line(data['pickupPlace'], 100)
        if place is None:
            errors['pickupPlace'] = 'Enter at most 100 characters.'
        else:
            changed['pickupPlace'] = place
    if 'areas' in data:
        areas = data['areas'] if isinstance(data['areas'], list) else [None]
        areas = [
            {'name': line(area.get('name'), 40), 'fee': area.get('fee')} if isinstance(area, dict) else None
            for area in areas
        ]
        names = [area['name'].casefold() for area in areas if area and area['name']]
        if len(areas) > MAX_AREAS or not all(area and area['name'] and whole(area['fee'], 0, MAX_FEE) for area in areas):
            errors['areas'] = f'Enter at most {MAX_AREAS} areas, each with a name of up to 40 characters and a whole fee.'
        elif len(set(names)) < len(names):
            errors['areas'] = 'Two areas have the same name.'
    return changed, areas, errors


def read_order(data, only_cart=False):
    """(an order's details, errors by field). Prices are never read, only the total the buyer agreed to."""
    data = data if isinstance(data, dict) else {}
    details, errors = {}, {}

    items = data.get('items') if isinstance(data.get('items'), list) else []
    items = [(item.get('product'), item.get('quantity')) if isinstance(item, dict) else (None, None) for item in items]
    good = all(whole(product, 1, 999_999_999) and whole(count, 1, orders.MAX_QUANTITY) for product, count in items)
    if not good or not 0 < len(items) <= orders.MAX_LINES or len({product for product, _ in items}) < len(items):
        errors['items'] = 'The cart is empty or not valid.'
    details['items'] = items

    area_id, checkout = data.get('area'), store.checkout()
    if area_id is None:
        details['delivery'] = {'area': None, 'name': 'Pickup', 'fee': 0}
        if not checkout['pickup']:
            errors['area'] = 'Choose where to deliver.'
    else:
        area = next((area for area in store.areas() if area['id'] == area_id), None)
        if area is None:
            errors['area'] = 'We no longer deliver there. Choose another area.'
        details['delivery'] = {'area': area_id, 'name': (area or {}).get('name'), 'fee': (area or {}).get('fee')}
    if only_cart:
        return details, errors

    for name, least, most, problem in (
        ('name', 2, 100, 'Enter your name.'),
        ('email', 0, 254, 'Enter an email address, or leave it empty.'),
        ('line1', 0 if area_id is None else 3, 50, 'Enter the street, building or place, in at most 50 characters.'),
        ('line2', 0, 50, 'Enter at most 50 characters.'),
        ('note', 0, 100, 'Enter at most 100 characters.'),
    ):
        value = line(data.get(name) or '', most)
        if value is None or len(value) < least:
            errors[name] = problem
        elif name in ('name', 'email'):
            details[name] = value
        else:
            details['delivery'][name] = value
    if details.get('email'):
        try:
            validate_email(details['email'])
        except ValidationError:
            errors['email'] = 'Enter an email address, or leave it empty.'
    details['phone'] = phone_number(data.get('phone'))
    if details['phone'] is None:
        errors['phone'] = 'Enter a phone number, such as 0772 123456.'

    details['checkout'] = data.get('checkout')
    if not isinstance(details['checkout'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,64}', details['checkout']):
        errors['checkout'] = 'Reload the page and try again.'
    details['visitor'] = line(data.get('visitor'), 64)
    if not details['visitor']:
        errors['visitor'] = "The shop didn't say who asks."
    total = data.get('total')
    try:
        details['total'] = Decimal(str(total)) if isinstance(total, (int, float)) and not isinstance(total, bool) else None
    except InvalidOperation:
        details['total'] = None
    if details['total'] is None or not details['total'].is_finite():
        errors['total'] = 'Reload the page and try again.'
    return details, errors


def found_order(token):
    """The order of a buyer's link. One that is wrong is like one that never was."""
    order = orders.find(token)
    if order is None:
        raise Http404
    return order


def phone_number(value):
    """In its international form, or None. A number without a country is Ugandan."""
    digits = re.sub(r'[\s().-]', '', value) if isinstance(value, str) else ''
    if re.fullmatch(r'0[1-9][0-9]{8}', digits):
        return f'+256{digits[1:]}'
    if re.fullmatch(r'256[1-9][0-9]{8}', digits):
        return f'+{digits}'
    return digits if re.fullmatch(r'\+[1-9][0-9]{7,14}', digits) else None


def line(value, most):
    """One line of text without control characters, or None when it is too long or not text."""
    text = ' '.join(''.join(c if c.isprintable() else ' ' for c in value).split()) if isinstance(value, str) else None
    return text if text is not None and len(text) <= most else None


def whole(value, least, most):
    """Whether it is a whole number in this range."""
    return isinstance(value, int) and not isinstance(value, bool) and least <= value <= most


def plain(value):
    """Amounts as JSON numbers."""
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return float(value) if isinstance(value, Decimal) else value


def hashed(key):
    """The key is random and long, so a plain hash is enough."""
    return hashlib.sha256(key.encode()).hexdigest()
