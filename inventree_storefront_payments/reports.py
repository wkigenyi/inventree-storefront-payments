"""The gateway's reports of payments: their signature, and passing them on to the storefront.

The storefront records a payment on its order, and ships a paid till sale, as it does when someone
has the order open. Nobody is signed in when a report arrives, so it is given a token of the
connection's own user for as long as the work takes.
"""

import contextlib
import datetime
import hashlib
import hmac
import logging
import time

from django.utils import timezone

from . import store
from .calls import order_of
from .remote import Failed, record_payment

logger = logging.getLogger('inventree')

TOLERANCE_SECONDS = 300
TOKEN_NAME = 'storefront-payments-report'
# A token should be gone within a minute. One that isn't was left by a process that died.
TOKEN_SECONDS = 600
REPORT = 'inventree_storefront_payments.reports.report'
# When to try again after a failure, as the gateway does with its webhooks.
FAILED_GAPS = (60, 5 * 60, 30 * 60, 2 * 3600, 6 * 3600, 12 * 3600)
# When to look again at a sale that is paid, while InvenTree ships it.
UNFINISHED_GAPS = (5, 60, *FAILED_GAPS[1:])


def signed(raw, header, secret, now=None):
    """Whether `header` (t=<seconds>,v1=<hex>) signs these bytes, within five minutes."""
    parts = dict(part.strip().split('=', 1) for part in (header or '').split(',') if '=' in part)
    sent, signature = parts.get('t', ''), parts.get('v1', '')
    if not (sent.isascii() and sent.isdigit()) or abs((now or time.time()) - int(sent)) > TOLERANCE_SECONDS:
        return False
    expected = hmac.new(secret.encode(), sent.encode() + b'.' + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.lower().encode())


@contextlib.contextmanager
def short_token(user_id):
    """An API token of this user, deleted afterwards whatever happens."""
    from users.models import ApiToken

    mine = ApiToken.objects.filter(name=TOKEN_NAME)
    mine.filter(created__lt=timezone.now() - datetime.timedelta(seconds=TOKEN_SECONDS)).delete()
    # InvenTree's tokens expire by the day; tomorrow, because the day may end while it is used.
    token = ApiToken.objects.create(
        user_id=user_id, name=TOKEN_NAME, expiry=datetime.date.today() + datetime.timedelta(days=1)
    )
    try:
        # Newer InvenTree keeps only a digest; the whole token is known just once.
        yield token.token if getattr(token, 'token_version', 1) == 2 else token.key
    finally:
        ApiToken.objects.filter(pk=token.pk).delete()


def report(reference, session_id=None, webhook_id='', failures=0, looks=0):
    """Has the storefront bring this payment's order up to date. Run by InvenTree's background worker.

    The storefront asks the gateway what became of the payment, so a report that comes twice, or
    late, does no harm.

    It never waits for InvenTree to ship: that is work for the same worker, often the only one. The
    task ends, and another looks again. Nor is a failure left to the worker, which would give up
    after some 20 minutes.
    """
    state, connection, _ = store.state()
    if state != store.CONNECTED or order_of(reference) is None:
        return
    try:
        with short_token(connection['reader']) as token:
            if record_payment(connection, token, reference, session_id):
                return
        gaps, tried = UNFINISHED_GAPS, looks
        looks += 1
        problem = 'It is paid, but its sale is not finished.'
    except Failed as failed:
        gaps, tried = FAILED_GAPS, failures
        failures += 1
        problem = str(failed)
    if tried >= len(gaps):
        logger.error('Storefront payments: gave up on %s. Open its order to bring it up to date. %s', reference, problem)
        return
    logger.warning('Storefront payments: %s again in %s seconds. %s', reference, gaps[tried], problem)
    later(REPORT, gaps[tried], reference, session_id, webhook_id, failures, looks)


def later(task, seconds, *args):
    """Has InvenTree's background worker run one of this plugin's tasks, once."""
    from django_q.models import Schedule

    Schedule.objects.create(
        name=TOKEN_NAME,
        func=task,
        args=repr(args),
        schedule_type=Schedule.ONCE,
        next_run=timezone.now() + datetime.timedelta(seconds=seconds),
    )
