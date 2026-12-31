"""The public shop's addresses, under shop/. Anyone can read the catalogue; superusers set the shop up."""

import logging
import time

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import FileResponse, Http404

from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from . import catalogue, store
from .views import PluginView

logger = logging.getLogger('inventree')

LENGTHS = {'name': 100, 'phone': 30, 'email': 254}
MAX_LOW_STOCK = 100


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
        response['Cache-Control'] = f'public, max-age={self.keep_seconds}' if good else 'no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class InfoView(ShopView):
    """Who sells here."""

    def get(self, request):
        """The shop's name and how to reach it."""
        return Response({
            'name': shop_name(self.shop),
            'currency': catalogue.currency(),
            'phone': self.shop['phone'],
            'email': self.shop['email'],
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


class ShopSettingsView(PluginView):
    """How the shop is set up. Superusers only."""

    def get(self, request):
        """The settings, and the tagged parts that shoppers don't see."""
        return Response(describe())

    def put(self, request):
        """Changes what is sent, and leaves the rest."""
        changed, errors = read_settings(request.data)
        if errors:
            return Response({'saved': False, 'errors': errors}, status=400)
        store.save_shop({**changed, 'changedAt': int(time.time()), 'changedBy': request.user.username[:60]})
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
