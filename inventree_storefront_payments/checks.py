"""The checks a connection has to pass before it is used. Each says in plain words what to do."""

import time

from .addresses import same
from .remote import Failed, Gateway, storefront_works

PASSED = 'passed'
WARNING = 'warning'
FAILED = 'failed'
SKIPPED = 'skipped'

WEBHOOK_WAIT_SECONDS = 20
WEBHOOK_POLL_SECONDS = 1

# What recording a payment and shipping a paid till sale need.
RIGHTS = [
    ('sales_order', 'view', 'see sales orders'),
    ('sales_order', 'add', 'add to sales orders'),
    ('sales_order', 'change', 'change sales orders'),
    ('stock', 'view', 'see stock'),
    ('stock', 'change', 'change stock'),
]


class Problem(Exception):
    """A check failed."""


class Run:
    """Runs the checks on one connection. After it, `facts` holds what the gateway said about the key."""

    def __init__(self, details, environment):
        self.details = details
        self.environment = environment
        self.gateway = Gateway(details['gatewayUrl'], details['apiKey'])
        self.capabilities = None
        self.currency = None
        self.results = []

    @property
    def passed(self):
        """No check failed."""
        return all(result['status'] in (PASSED, WARNING) for result in self.results)

    @property
    def facts(self):
        """What to keep with the connection."""
        return {'merchantCode': self.capabilities['merchantCode'], 'environment': self.capabilities['environment']}

    def run(self):
        """Every check in order. After a failure the rest are skipped: they build on each other."""
        stopped = False
        for key, title, check in [
            ('gateway', 'The gateway accepts the API key', self.key),
            ('environment', 'The key is for the right kind of payments', self.kind),
            ('currency', 'The currency is supported', self.currencies),
            ('methods', 'There is a way to pay', self.methods),
            ('reader', 'The storefront user has the rights it needs', self.rights),
            ('storefront', 'The storefront can record payments here', self.storefront),
            ('webhookUrl', 'The gateway reports payments to this InvenTree', self.webhook_url),
            ('webhookSecret', 'The reports are signed with this secret', self.webhook_secret),
        ]:
            if stopped:
                self.results.append({'key': key, 'title': title, 'status': SKIPPED, 'message': ''})
                continue
            status = PASSED
            try:
                message, warning = check()
                status = WARNING if warning else PASSED
            except (Problem, Failed) as problem:
                status, message, stopped = FAILED, str(problem), True
            self.results.append({'key': key, 'title': title, 'status': status, 'message': message})
        return self.results

    # Each check returns (message, is it a warning), or raises.

    def key(self):
        """The gateway knows the key."""
        self.capabilities = self.gateway.capabilities()
        return f'Connected as {self.capabilities["merchantCode"]}.', False

    def kind(self):
        """TEST or LIVE, as the person expects."""
        found = self.capabilities.get('environment')
        if found != self.environment:
            raise Problem(f'This is a {found} key, and you chose {self.environment}. Change one of them.')
        return ('Payments move real money.' if found == 'LIVE' else 'No real money moves.'), False

    def currencies(self):
        """InvenTree's currency is one the gateway takes."""
        from common.currency import currency_code_default
        from company.models import Company

        self.currency = str(currency_code_default())
        supported = self.capabilities.get('currencies') or []
        if self.currency not in supported:
            raise Problem(
                f"InvenTree's default currency is {self.currency}, and the gateway takes {', '.join(supported) or 'none'}. "
                'Amounts are never converted, so nothing could be paid.'
            )
        others = (
            Company.objects.filter(is_customer=True, active=True).exclude(currency__in=[*supported, '']).count()
        )
        if others:
            return (
                f"{self.currency}. {others} customer(s) use a currency the gateway doesn't take: "
                "their orders can't be paid online.",
                True,
            )
        return f'{self.currency}.', False

    def methods(self):
        """Something can be paid with now."""
        usable, reasons = [], []
        for method in self.capabilities['paymentMethods']:
            name = {'MOBILE_MONEY': 'Mobile money', 'CARD': 'Card'}.get(method.get('method'), method.get('method'))
            limit = next((x for x in method.get('limits') or [] if x.get('currency') == self.currency), None)
            if method.get('available') and limit:
                usable.append(f'{name}, {limit["minAmount"]:,} to {limit["maxAmount"]:,} {self.currency}')
            else:
                reasons.append(f'{name}: {method.get("unavailableReason") or f"not in {self.currency}"}')
        if not usable:
            raise Problem(f'Nothing can be paid with now. {". ".join(reasons)}.')
        return '. '.join([*usable, *(f'Not available: {reason}' for reason in reasons)]) + '.', False

    def rights(self):
        """The user the storefront works as may record payments."""
        from django.contrib.auth import get_user_model

        from users.permissions import check_user_role

        user = get_user_model().objects.filter(pk=self.details['reader'], is_active=True).first()
        if user is None:
            raise Problem(f'The user {self.details["readerName"]} no longer exists or is not active.')
        missing = [label for role, right, label in RIGHTS if not check_user_role(user, role, right)]
        if missing:
            raise Problem(f"The user {user.username} can't {', '.join(missing)}. Give one of their groups these rights.")
        if user.is_superuser:
            return f'{user.username} is a superuser, which is more than the storefront needs. Use a separate user.', True
        if not check_user_role(user, 'sales_order', 'delete'):
            return f"{user.username} can't delete from sales orders, so empty shipments of till sales stay.", True
        return f'{user.username}.', False

    def storefront(self):
        """The storefront reaches this InvenTree, and works as the right user."""
        from .reports import short_token

        with short_token(self.details['reader']) as token:
            storefront_works(self.details, token)
        return f'{self.details["storefrontUrl"]}.', False

    def webhook_url(self):
        """The merchant's webhook URL at the gateway is this plugin."""
        webhook = self.capabilities.get('webhook') or {}
        expected = webhook_address(self.details)
        if not webhook.get('url'):
            raise Problem(f'No webhook URL is set at the gateway. Set it there to {expected}')
        if not same(webhook['url'], expected):
            raise Problem(f'The webhook URL at the gateway is {webhook["url"]}. Change it there to {expected}')
        if webhook.get('problem'):
            raise Problem(f"The gateway can't use the webhook URL: {webhook['problem']}.")
        return f'{expected}', False

    def webhook_secret(self):
        """A real webhook arrives here, and its signature is right."""
        webhook_id = self.gateway.send_test()
        deadline = time.monotonic() + WEBHOOK_WAIT_SECONDS
        while True:
            sent = self.gateway.webhook(webhook_id)
            if sent.get('status') == 'DELIVERED':
                return 'A test webhook arrived and its signature is right.', False
            if sent.get('attempts') or sent.get('status') in ('DEAD', 'SKIPPED'):
                break
            if time.monotonic() >= deadline:
                raise Problem("The gateway hasn't sent the test webhook yet. Try again in a minute.")
            time.sleep(WEBHOOK_POLL_SECONDS)
        if sent.get('lastResponseCode') == 400:
            raise Problem('The test webhook arrived, but the webhook secret is not the one the gateway uses.')
        raise Problem(f"The test webhook didn't arrive: {sent.get('lastError') or 'no reason given'}.")


def webhook_address(details):
    """Where the gateway has to report payments."""
    from .plugin import SLUG

    return f'{details["inventreeUrl"]}/plugin/{SLUG}/webhook/'
