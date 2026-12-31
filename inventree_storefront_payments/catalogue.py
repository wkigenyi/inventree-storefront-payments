"""What the public shop sells: the parts a business published, and only what shoppers may know of them.

Anyone on the internet can read this. So a product is built from a list of allowed fields, and a
field InvenTree adds one day is not published by accident.
"""

import hashlib
import math
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import PurePosixPath

from django.core.cache import cache
from django.db.models import Q, Sum

from .version import VERSION

# The till sells every salable part. Only parts with this tag are sold online.
TAG = 'shop'
CACHE_SECONDS = 30
PAGE_SIZE = 24
MAX_PAGE_SIZE = 100
SORTS = ('name', 'price-asc', 'price-desc')
LEFT_OUT = 50
# Never SVG: it can hold a script, which would run as InvenTree's own page.
IMAGE_TYPES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.gif': 'image/gif',
}


def currency():
    """The currency the shop sells in: InvenTree's default one."""
    from common.currency import currency_code_default

    return currency_code_default()


def everything():
    """Every published product, by name. At most half a minute old."""
    code = currency()
    key = f'storefront-payments:catalogue:{VERSION}:{code}'
    found = cache.get(key)
    if found is None:
        found = _load(code)
        cache.set(key, found, CACHE_SECONDS)
    return found


def fresh(ids):
    """These products as they are this moment, for an order."""
    return _load(currency(), ids)


def price_for(product, quantity):
    """The price of one when buying this many. Below the first quantity the first price holds, as in InvenTree."""
    price = product['prices'][0]['price']
    for entry in product['prices']:
        if entry['quantity'] <= quantity:
            price = entry['price']
    return price


def find(product_id):
    """One published product, or None."""
    return next((product for product in everything() if product['id'] == product_id), None)


def browse(search='', category=None, sort='name', page=1, size=PAGE_SIZE, low=0):
    """One page of products. The categories are those of everything published, with their counts."""
    products = everything()
    categories = {}
    for product in products:
        if product['category']:
            entry = categories.setdefault(product['category']['id'], {**product['category'], 'count': 0})
            entry['count'] += 1
    terms = search.casefold().split()
    matches = [
        product
        for product in products
        if (category is None or (product['category'] or {}).get('id') == category)
        and all(term in product['text'] for term in terms)
    ]
    if sort in ('price-asc', 'price-desc'):
        # Sorting is stable, so equal prices stay in order of name.
        matches.sort(key=lambda product: product['prices'][0]['price'], reverse=sort == 'price-desc')
    pages = max(1, math.ceil(len(matches) / size))
    page = min(max(1, page), pages)
    return {
        'products': [public(product, low) for product in matches[(page - 1) * size : page * size]],
        'total': len(matches),
        'page': page,
        'pageCount': pages,
        'categories': sorted(categories.values(), key=lambda entry: entry['name'].casefold()),
    }


def public(product, low):
    """The product as shoppers see it. `low`: from how few left the number is told."""
    free = product['free']
    if free is None or free > low:
        stock = {'state': 'IN_STOCK'}
    elif free > 0:
        stock = {'state': 'LOW', 'left': free}
    else:
        stock = {'state': 'OUT'}
    image = None
    if product['image']:
        # The name changes with the picture, so browsers fetch a new one at once.
        version = hashlib.sha256(product['image'].encode()).hexdigest()[:12]
        address = f'images/{product["id"]}/?v={version}'
        image = {'full': address, 'small': f'{address}&size=small'}
    return {
        'id': product['id'],
        'name': product['name'],
        'description': product['description'],
        'category': product['category'],
        'units': product['units'],
        'image': image,
        'prices': [{'quantity': float(entry['quantity']), 'price': float(entry['price'])} for entry in product['prices']],
        'stock': stock,
    }


def image_file(product, small):
    """(open file, content type) of a product's main image, or None."""
    from part.models import Part

    name = product['image']
    if not name:
        return None
    path = PurePosixPath(name)
    storage = Part._meta.get_field('image').storage
    # InvenTree keeps a 256 pixel copy next to the image.
    names = [str(path.with_name(f'{path.stem}.preview{path.suffix}')), name] if small else [name]
    for candidate in names:
        try:
            return storage.open(candidate, 'rb'), IMAGE_TYPES[path.suffix.lower()]
        except FileNotFoundError:
            continue
    return None


def left_out():
    """Parts tagged for the shop that shoppers don't see, and why. For people who run the shop."""
    shown = {product['id'] for product in _load(currency())}
    found = []
    for part in _tagged().exclude(pk__in=shown).order_by('name')[:LEFT_OUT]:
        if not part.active:
            reason = 'INACTIVE'
        elif not part.salable:
            reason = 'NOT_SALABLE'
        elif part.is_template:
            reason = 'TEMPLATE'
        else:
            reason = 'NO_PRICE'
        found.append({'id': part.pk, 'name': part.name, 'reason': reason})
    return found


def _tagged():
    from part.models import Part

    return Part.objects.filter(tags__name__iexact=TAG).distinct()


def _load(code, ids=None):
    tagged = _tagged() if ids is None else _tagged().filter(pk__in=ids)
    parts = tagged.filter(active=True, salable=True, is_template=False)
    free = _free_stock(parts)
    products = []
    for part in parts.select_related('category').prefetch_related('salepricebreaks'):
        prices = _prices(part, code)
        if not prices:
            continue
        name = part.image.name if part.image else ''
        products.append({
            'id': part.pk,
            'name': part.name,
            'description': part.description or '',
            'category': {'id': part.category.pk, 'name': part.category.name} if part.category else None,
            'units': part.units or '',
            'image': name if PurePosixPath(name).suffix.lower() in IMAGE_TYPES else '',
            'prices': prices,
            # None: software and services, which don't run out.
            'free': None if part.virtual else max(0, math.floor(free[part.pk])),
            'text': f'{part.name} {part.description or ""} {part.keywords or ""}'.casefold(),
        })
    products.sort(key=lambda product: (product['name'].casefold(), product['id']))
    return products


def _prices(part, code):
    """The part's price per quantity in this currency, as the staff's shop and till work it out.

    Prices in the currency count as they are. Only a part without any is converted, with
    InvenTree's rates. Nothing is given away: a price of zero is no price.
    """
    from djmoney.contrib.exchange.exceptions import MissingRate
    from djmoney.contrib.exchange.models import convert_money

    own, converted = [], []
    for entry in part.salepricebreaks.all():
        if entry.price is None:
            continue
        is_own = str(entry.price.currency) == code
        try:
            amount = entry.price.amount if is_own else convert_money(entry.price, code).amount
        except MissingRate:
            continue
        amount = Decimal(amount).quantize(Decimal('0.01'), ROUND_HALF_UP)
        if amount > 0:
            (own if is_own else converted).append({'quantity': entry.quantity, 'price': amount})
    return sorted(own or converted, key=lambda entry: entry['quantity'])


def sellable(parts):
    """The stock items that can be sold online: here, not expired, and without serial numbers.

    Somebody has to choose a serial number, so those are not sold online.
    """
    from common.settings import get_global_setting
    from stock.models import StockItem

    ids = parts.order_by().values('pk')
    items = StockItem.objects.filter(StockItem.IN_STOCK_FILTER, part__in=ids).filter(
        Q(serial__isnull=True) | Q(serial='')
    )
    if not get_global_setting('STOCK_ALLOW_EXPIRED_SALE') and get_global_setting('STOCK_ENABLE_EXPIRY'):
        items = items.exclude(StockItem.get_expired_filter())
    return items


def _free_stock(parts):
    """Stock that can be sold online and isn't promised to an order, by part."""
    from build.models import BuildItem
    from build.status_codes import BuildStatusGroups
    from order.models import SalesOrderAllocation, TransferOrderAllocation
    from order.status_codes import SalesOrderStatusGroups, TransferOrderStatusGroups

    items = sellable(parts)
    kept = items.order_by().values('pk')
    free = defaultdict(Decimal)

    def add(rows, sign):
        for part_id, total in rows:
            free[part_id] += sign * (total or 0)

    add(items.order_by().values_list('part').annotate(total=Sum('quantity')), 1)
    add(
        SalesOrderAllocation.objects.filter(
            item__in=kept, line__order__status__in=SalesOrderStatusGroups.OPEN, shipment__shipment_date=None
        ).order_by().values_list('item__part').annotate(total=Sum('quantity')),
        -1,
    )
    add(
        TransferOrderAllocation.objects.filter(
            item__in=kept, line__order__status__in=TransferOrderStatusGroups.OPEN
        ).order_by().values_list('item__part').annotate(total=Sum('quantity')),
        -1,
    )
    add(
        BuildItem.objects.filter(
            stock_item__in=kept, build_line__build__status__in=BuildStatusGroups.ACTIVE_CODES
        ).order_by().values_list('stock_item__part').annotate(total=Sum('quantity')),
        -1,
    )
    return free
