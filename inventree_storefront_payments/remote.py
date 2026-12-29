"""Calls to the payment gateway and the storefront."""

import hashlib
import hmac
import secrets

import requests

TIMEOUT = (5, 10)


class Failed(Exception):
    """The call gave nothing usable. The message is for the person connecting."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _call(who, method, url, **kwargs):
    try:
        # No redirects: a key must only reach the address that was entered.
        response = requests.request(method, url, timeout=TIMEOUT, allow_redirects=False, **kwargs)
    except requests.exceptions.SSLError as error:
        raise Failed(f"{who}'s certificate isn't valid, so the connection isn't safe.") from error
    except requests.exceptions.RequestException as error:
        raise Failed(f"{who} didn't answer. Check the address, and that it is running.") from error
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, body if isinstance(body, dict) else {}


class Gateway:
    """The payment gateway, as the merchant."""

    def __init__(self, url, api_key):
        self.url = url
        self.headers = {'Authorization': f'Bearer {api_key}', 'Accept': 'application/json'}

    def _ask(self, method, path, expected):
        status, body = _call('The gateway', method, f'{self.url}{path}', headers=self.headers)
        if status in (401, 403):
            raise Failed('The gateway refused the API key.', status)
        if status == 429:
            raise Failed('The gateway is getting too many requests. Try again in a minute.', status)
        if status == 404:
            raise Failed("The gateway doesn't know this request. It may need updating.", status)
        if status != expected:
            raise Failed(f'The gateway answered with an error ({status}).', status)
        return body

    def capabilities(self):
        """What the key can do."""
        body = self._ask('GET', '/api/v1/capabilities', 200)
        if not isinstance(body.get('paymentMethods'), list) or not body.get('merchantCode'):
            raise Failed('Something answered at that address, but not as the payment gateway does.')
        return body

    def send_test(self):
        """Sends a test webhook; returns its id."""
        return self._ask('POST', '/api/v1/webhooks/test', 202)['webhookId']

    def webhook(self, webhook_id):
        """How one webhook went."""
        return self._ask('GET', f'/api/v1/webhooks/{webhook_id}', 200)


def proof(secret, connection_id, nonce):
    """What the storefront answers when it has read this connection. The prefix keeps it from ever being a webhook's signature."""
    message = f'connection-check:{connection_id}:{nonce}'
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def storefront_reads(details):
    """Asks the storefront to prove that it reads these details from here. Raises Failed when it doesn't."""
    nonce = secrets.token_hex(16)
    suffix = f'/{details["accountName"]}' if details['accountName'] else ''
    status, body = _call(
        'The storefront',
        'POST',
        f'{details["storefrontUrl"]}/api/sales/payments/connection-check{suffix}',
        json={'id': details['id'], 'nonce': nonce},
    )
    if status == 404:
        raise Failed("The storefront doesn't have this check. It may need updating, or the address is wrong.", status)
    if status == 429:
        raise Failed('The storefront is getting too many checks. Try again in a minute.', status)
    if status != 200:
        raise Failed(
            f"The storefront couldn't read the connection from InvenTree ({status}). Check that its InvenTree token "
            f'belongs to the user {details["readerName"]}.',
            status,
        )
    answer = body.get('proof')
    if not isinstance(answer, str) or not hmac.compare_digest(
        answer.encode(), proof(details['webhookSecret'], details['id'], nonce).encode()
    ):
        raise Failed('The storefront read another connection than this one. It may be linked to another InvenTree server.')
