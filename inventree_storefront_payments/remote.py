"""Calls to the payment gateway and the storefront."""

import requests

TIMEOUT = (5, 10)
# Recording a payment and shipping a till sale take the storefront several requests to InvenTree.
RECORD_TIMEOUT = (5, 60)


class Failed(Exception):
    """The call gave nothing usable. The message is for the person connecting."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _call(who, method, url, timeout=TIMEOUT, **kwargs):
    try:
        # No redirects: a key must only reach the address that was entered.
        response = requests.request(method, url, timeout=timeout, allow_redirects=False, **kwargs)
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

    def pass_on(self, method, path, params=None, json=None, headers=None):
        """(status, body) of someone's call, whatever the gateway answers. The caller has checked it."""
        status, body = _call(
            'The gateway', method, f'{self.url}{path}', params=params, json=json, headers={**self.headers, **(headers or {})}
        )
        if 300 <= status < 400:
            raise Failed('The gateway redirects. Its address has to be corrected.', status)
        return status, body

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


def storefront_works(details, token):
    """The storefront reaches this InvenTree at the address given, and works as the right user."""
    status, body = _call(
        'The storefront',
        'POST',
        f'{details["storefrontUrl"]}/api/sales/payments/connection-check',
        json={'server': details['inventreeUrl'], 'token': token},
        timeout=(5, 25),
    )
    if status == 404:
        raise Failed("The storefront doesn't have this check. It may need updating, or the address is wrong.", status)
    if status == 429:
        raise Failed('The storefront is getting too many checks. Try again in a minute.', status)
    if status != 200 or body.get('username') != details['readerName']:
        raise Failed(
            f"The storefront couldn't work with InvenTree at {details['inventreeUrl']}. Check that this is the address "
            'people sign in with, and that it can be reached over the internet.',
            status,
        )


def record_payment(connection, token, reference, session_id):
    """Has the storefront bring this payment's order up to date with the gateway.

    False when that is done but the sale isn't finished: its stock is still to be shipped.
    """
    status, _ = _call(
        'The storefront',
        'POST',
        f'{connection["storefrontUrl"]}/api/sales/payments/report',
        json={
            'server': connection['inventreeUrl'],
            'token': token,
            'reference': reference,
            'session': session_id,
        },
        timeout=RECORD_TIMEOUT,
    )
    if status not in (200, 202):
        raise Failed(f"The storefront couldn't record the payment {reference} ({status}).", status)
    return status == 200
