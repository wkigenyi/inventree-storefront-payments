"""The plugin itself: its settings and its addresses under /plugin/storefront-payments/."""

from django.urls import path

from plugin import InvenTreePlugin
from plugin.mixins import SettingsMixin, UrlsMixin

from .version import VERSION

SLUG = 'storefront-payments'


def _guard(key):
    """Refuses changes made anywhere but in this plugin, such as InvenTree's own settings API."""

    def validate(value):
        from .store import refuse_outside_change

        refuse_outside_change(key, value)

    return validate


def _setting(key, name):
    return {
        'name': name,
        'description': 'Encrypted. Changed on the plugin page only.',
        'default': '',
        'protected': True,
        'hidden': True,
        'validator': _guard(key),
    }


class StorefrontPaymentsPlugin(SettingsMixin, UrlsMixin, InvenTreePlugin):
    """Holds the storefront's connection to the payment gateway."""

    NAME = 'StorefrontPayments'
    SLUG = SLUG
    TITLE = 'Storefront payments'
    DESCRIPTION = 'Connects the storefront to the payment gateway, and tests the connection before it is used'
    VERSION = VERSION
    AUTHOR = 'Wilfred Kigenyi'
    MIN_VERSION = '1.0.0'

    SETTINGS = {
        'CONNECTION': _setting('CONNECTION', 'Connection'),
        'CANDIDATE': _setting('CANDIDATE', 'Connection being tested'),
        'HISTORY': _setting('HISTORY', 'Changes'),
        'SHOP': _setting('SHOP', 'Online shop'),
        'CHECKOUT': _setting('CHECKOUT', 'Online shop: orders'),
        'AREAS': _setting('AREAS', 'Online shop: delivery areas'),
    }

    def __init__(self):
        """Has buyers told when their orders change."""
        super().__init__()
        from .mails import watch

        watch()

    def setup_urls(self):
        """The page for people, and the addresses the page, the storefront and the gateway use."""
        from InvenTree.permissions import auth_exempt

        from . import shop, views

        return [
            path('', views.PageView.as_view(), name='page'),
            path('status/', views.StatusView.as_view(), name='status'),
            path('connect/', views.ConnectView.as_view(), name='connect'),
            path('test/', views.CheckView.as_view(), name='test'),
            path('connection/', views.ConnectionView.as_view(), name='connection'),
            path('summary/', views.SummaryView.as_view(), name='summary'),
            path('gateway/', views.GatewayView.as_view(), name='gateway'),
            # The gateway isn't signed in to InvenTree: its signature is checked instead.
            path('webhook/', auth_exempt(views.WebhookView.as_view()), name='webhook'),
            # The public shop: anyone may read it, while it is switched on.
            path('shop/info/', auth_exempt(shop.InfoView.as_view()), name='shop-info'),
            path('shop/products/', auth_exempt(shop.ProductsView.as_view()), name='shop-products'),
            path('shop/products/<int:product>/', auth_exempt(shop.ProductView.as_view()), name='shop-product'),
            path('shop/images/<int:product>/', auth_exempt(shop.ImageView.as_view()), name='shop-image'),
            # Orders: only for the shop's own server, which has the shop key.
            path('shop/quote/', auth_exempt(shop.QuoteView.as_view()), name='shop-quote'),
            path('shop/orders/', auth_exempt(shop.OrdersView.as_view()), name='shop-orders'),
            path('shop/orders/<str:token>/', auth_exempt(shop.OrderView.as_view()), name='shop-order'),
            path('shop/orders/<str:token>/pay/', auth_exempt(shop.PayView.as_view()), name='shop-order-pay'),
            path('shop/key/', shop.ShopKeyView.as_view(), name='shop-key'),
            path('shop/settings/', shop.ShopSettingsView.as_view(), name='shop-settings'),
        ]
