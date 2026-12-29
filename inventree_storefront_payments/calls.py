"""What people may ask the gateway for through this plugin, with the merchant's key.

The storefront asks as the person who is signed in to it. The key stays here, so the person's rights
and the order in InvenTree are checked here too: whoever has a token can ask without the storefront.
"""

import math
import re

from .addresses import within
from .remote import Failed

ID = r'[A-Za-z0-9_-]{1,64}'
REFERENCE = re.compile(r'^(.+)-(?:MM|QR|WEB)\d+(?:-\d+)?$')
KEY = re.compile(r'^[\x21-\x7e]{1,200}$')

# (method, path, the right on sales orders it needs, what it is)
CALLS = [
    ('GET', re.compile(r'^/api/v1/capabilities$'), 'view', 'capabilities'),
    ('GET', re.compile(r'^/api/v1/payments$'), 'view', 'find'),
    ('GET', re.compile(r'^/api/v1/checkout-sessions$'), 'view', 'find'),
    ('POST', re.compile(r'^/api/v1/payments$'), 'change', 'pay'),
    ('POST', re.compile(r'^/api/v1/checkout-sessions$'), 'change', 'pay'),
    ('POST', re.compile(rf'^/api/v1/checkout-sessions/{ID}/cancel$'), 'change', 'cancel'),
    ('GET', re.compile(rf'^/api/v1/payments/({ID})/refunds$'), 'view', 'refunds'),
    # Money leaves the business: more than taking a payment.
    ('POST', re.compile(rf'^/api/v1/payments/({ID})/refunds$'), 'delete', 'refund'),
]
# Everything else a caller sends is dropped, such as an address for the gateway to report to.
PAY_FIELDS = {
    'amount', 'currency', 'msisdn', 'provider', 'merchantReference', 'description', 'paymentMethods', 'returnUrl',
    'expiresInSeconds',
}
REFUND_FIELDS = {'amount', 'reason'}


class Refused(Exception):
    """The plugin doesn't pass this on. Answered as the gateway would refuse it."""

    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.answer = status, {'status': status, 'code': code, 'detail': message}


def order_of(reference):
    """The sales order a payment's reference belongs to, or None."""
    from order.models import SalesOrder

    match = REFERENCE.match(reference) if isinstance(reference, str) else None
    return SalesOrder.objects.filter(reference__iexact=match.group(1)).first() if match else None


def _payable(payload):
    """The payment is for an order here, in its currency, and for no more than it costs."""
    from order.status_codes import SalesOrderStatus

    order = order_of(payload.get('merchantReference'))
    if order is None:
        raise Refused('ORDER_NOT_FOUND', 'There is no sales order for this payment')
    if order.status == SalesOrderStatus.CANCELLED.value:
        raise Refused('ORDER_CANCELLED', 'This order is cancelled')
    if payload.get('currency') != order.currency:
        raise Refused('ORDER_CURRENCY', f'This order is in {order.currency}')
    amount = payload.get('amount')
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not amount > 0:
        raise Refused('ORDER_AMOUNT', 'Enter an amount above zero')
    # Storefronts round up to whole shillings.
    if amount > math.ceil(order.total_price.amount if order.total_price else 0):
        raise Refused('ORDER_AMOUNT', 'That is more than the order costs')


def right_for(method, path):
    """(the right it needs, what it is, the payment's id), or None for a call that isn't passed on."""
    for allowed, pattern, right, kind in CALLS:
        match = pattern.match(path) if method == allowed and isinstance(path, str) else None
        if match:
            return right, kind, match.group(1) if pattern.groups else None
    return None


def ask(gateway, connection, kind, payment_id, method, path, query, payload, key):
    """(status, body) as the gateway answered, or as this plugin refused. Raises Failed without an answer."""
    params, headers, body = None, {}, None
    try:
        if kind == 'find':
            reference = query.get('merchantReference')
            if order_of(reference) is None:
                raise Refused('ORDER_NOT_FOUND', 'There is no sales order for this payment', 404)
            params = {'merchantReference': reference}
        elif kind == 'pay':
            _payable(payload)
            body = {name: value for name, value in payload.items() if name in PAY_FIELDS}
            if 'returnUrl' in body and not within(body['returnUrl'], connection['storefrontUrl']):
                raise Refused(
                    'RETURN_ADDRESS',
                    f'The payment gateway is connected for {connection["storefrontUrl"]}. Open the shop there, or '
                    'ask an administrator to change the address under Settings, Payments',
                )
            # The same attempt is the same payment, however often it is sent.
            headers['Idempotency-Key'] = body['merchantReference']
        elif kind == 'refund':
            if not isinstance(key, str) or not KEY.match(key):
                raise Refused('KEY_MISSING', 'A refund needs its Idempotency-Key')
            body = {name: value for name, value in payload.items() if name in REFUND_FIELDS}
            headers['Idempotency-Key'] = key
        if kind in ('refund', 'refunds'):
            status, payment = gateway.pass_on('GET', f'/api/v1/payments/{payment_id}')
            if status != 200:
                return status, payment
            if order_of(payment.get('merchantReference')) is None:
                raise Refused('ORDER_NOT_FOUND', 'This payment is not for a sales order here', 404)
        return gateway.pass_on(method, path, params=params, json=body, headers=headers)
    except Refused as refused:
        return refused.answer


__all__ = ['Failed', 'ask', 'order_of', 'right_for']
