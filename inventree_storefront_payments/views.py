"""The plugin's addresses. Superusers set the connection up; people with rights to sales orders use it."""

import json
import logging
import re
import time
import uuid
from importlib.resources import files

from django.http import HttpResponse, HttpResponseForbidden
from django.middleware.csrf import get_token
from django.views.generic import View

from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from users.authentication import ApiTokenAuthentication

from . import calls, store
from .addresses import clean
from .checks import Run, webhook_address
from .remote import Failed, Gateway
from .reports import REPORT, signed
from .version import VERSION

logger = logging.getLogger('inventree')

# A webhook of the gateway is a few hundred bytes.
MAX_WEBHOOK = 64 * 1024
KEY = re.compile(r'^mk_(test|live)_[\x21-\x7e]{8,190}$')
SECRET = re.compile(r'^whsec_[\x21-\x7e]{8,190}$')


class IsSuperuser(BasePermission):
    """Asked from the database on every request, so a right taken away is gone at once."""

    message = 'Only superusers can see and change the payment connection.'

    def has_permission(self, request, view):
        """Superusers only."""
        return bool(request.user and request.user.is_active and request.user.is_superuser)


class PluginView(APIView):
    """JSON only, never cached, signed in with a session or an API token."""

    authentication_classes = [ApiTokenAuthentication, SessionAuthentication]
    permission_classes = [IsSuperuser]
    renderer_classes = [JSONRenderer]

    def finalize_response(self, request, response, *args, **kwargs):
        """Nothing here may be kept by a browser or proxy."""
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response


def hint(secret):
    """Enough of a secret to recognise it by."""
    prefix = re.match(r'mk_(?:test|live)_|whsec_', secret)
    return f'{prefix.group() if prefix else ""}…{secret[-4:]}'


def describe():
    """The connection for people: no secrets."""
    state, connection, removed = store.state()
    shown = None
    if connection:
        shown = {
            key: connection.get(key)
            for key in (
                'gatewayUrl', 'storefrontUrl', 'inventreeUrl', 'merchantCode', 'environment', 'testedAt', 'testedBy'
            )
        }
        shown['reader'] = connection['readerName']
        shown['apiKey'] = hint(connection['apiKey'])
        shown['webhookSecret'] = hint(connection['webhookSecret'])
        shown['webhookUrl'] = webhook_address(connection)
    return {
        # Storefronts tell by this what they can ask.
        'version': VERSION,
        'state': state,
        'removed': removed,
        'connection': shown,
        'testing': store.candidate() is not None,
        'history': store.history(),
    }


class StatusView(PluginView):
    """What is connected now."""

    def get(self, request):
        """The state, without secrets."""
        return Response(describe())


class ConnectView(PluginView):
    """Tests new details, and uses them when every check passes."""

    def post(self, request):
        """The details in use stay in use unless the new ones pass."""
        _, current, _ = store.state()
        details, environment, errors = read_details(request.data, current)
        if errors:
            return Response({'saved': False, 'errors': errors}, status=400)
        try:
            store.begin(details)
        except store.Busy:
            return Response({'saved': False, 'detail': 'Another test is running. Try again in two minutes.'}, status=409)
        except store.TooLong:
            return Response({'saved': False, 'detail': 'These details are too long to keep.'}, status=400)
        saved = False
        try:
            run = Run(details, environment)
            checks = run.run()
            if run.passed:
                facts = {**run.facts, 'testedAt': int(time.time()), 'testedBy': request.user.username[:60]}
                saved = store.promote(details['id'], facts, request.user.username, changes(current, details, facts))
        finally:
            if not saved:
                store.end(details['id'])
        if saved:
            logger.info('Storefront payments: connection changed by user %s', request.user.pk)
            return Response({'saved': True, 'checks': checks, **describe()})
        detail = 'Nothing was changed.' if not run.passed else 'The test took too long. Nothing was changed.'
        return Response({'saved': False, 'detail': detail, 'checks': checks, **describe()}, status=422)


class CheckView(PluginView):
    """Tests the connection in use."""

    def post(self, request):
        """Changes nothing but the time of the last good test."""
        state, connection, _ = store.state()
        if state != store.CONNECTED:
            return Response({'passed': False, 'detail': 'There is nothing to test yet.'}, status=409)
        run = Run(connection, connection['environment'])
        checks = run.run()
        if run.passed:
            store.update_facts(
                connection['id'], {'testedAt': int(time.time()), 'testedBy': request.user.username[:60]}
            )
        return Response({'passed': run.passed, 'checks': checks, **describe()})


class ConnectionView(PluginView):
    """The connection in use. Its secrets can't be read, by anyone."""

    def delete(self, request):
        """Payments are off from now on."""
        store.remove(request.user.username)
        logger.info('Storefront payments: connection removed by user %s', request.user.pk)
        return Response(describe())


class SummaryView(PluginView):
    """Whether payments can be taken, for everyone who is signed in."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        """The state, and whether the money is real."""
        state, connection, removed = store.state()
        shown = connection and {key: connection[key] for key in ('id', 'merchantCode', 'environment', 'storefrontUrl')}
        return Response({
            'state': state,
            'removed': removed,
            'connection': shown,
            # That it is here tells storefronts that this version has a public shop.
            # The customer lets them find its orders: none before the first one.
            'shop': {'enabled': store.shop()['enabled'], 'customer': store.checkout()['customer']},
        })


class GatewayView(PluginView):
    """Asks the gateway something with the merchant's key, for someone who may."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        """`{method, path, query, body, key}`. 200 `{status, body}` with whatever the gateway answered."""
        from users.permissions import check_user_role

        data = request.data if isinstance(request.data, dict) else {}
        method, path = data.get('method'), data.get('path')
        call = calls.right_for(method, path)
        if call is None:
            return Response({'detail': 'This is not something to ask the gateway here.'}, status=400)
        right, kind, payment_id = call
        if not check_user_role(request.user, 'sales_order', right):
            what = 'give money back' if kind == 'refund' else 'do this'
            return Response({'detail': f'You need the right to {right} sales orders to {what}.'}, status=403)
        state, connection, removed = store.state()
        if state != store.CONNECTED:
            return Response({'detail': 'No gateway is connected.', 'state': state, 'removed': removed}, status=409)
        query, body = (data.get(name) if isinstance(data.get(name), dict) else {} for name in ('query', 'body'))
        try:
            status, answer = calls.ask(
                Gateway(connection['gatewayUrl'], connection['apiKey']),
                connection, kind, payment_id, method, path, query, body, data.get('key'),
            )
        except Failed as failed:
            return Response({'detail': str(failed)}, status=502)
        if kind == 'refund':
            logger.info('Storefront payments: refund of %s asked by user %s: %s', payment_id, request.user.pk, status)
        return Response({'status': status, 'body': answer})


class WebhookView(APIView):
    """Where the gateway reports payments. Public: the signature is the credential."""

    authentication_classes = []
    permission_classes = []
    # InvenTree allows strangers 20 requests a minute, which a busy shop's payments pass.
    throttle_classes = []
    renderer_classes = [JSONRenderer]

    def post(self, request):
        """2xx tells the gateway it is done; anything else makes it send the report again later."""
        from InvenTree.tasks import offload_task

        if int(request.META.get('CONTENT_LENGTH') or 0) > MAX_WEBHOOK:
            return Response({'detail': 'Too long.'}, status=413)
        raw = request.body
        try:
            event = json.loads(raw)
            kind, payment = event['type'], event.get('data') or {}
            reference, session_id = payment.get('merchantReference'), payment.get('checkoutSessionId')
        except (ValueError, KeyError, TypeError, AttributeError):
            return Response({'detail': 'Not a report of the gateway.'}, status=400)
        state, connection, _ = store.state()
        # While new details are tested, a test has to be signed with their secret: were the one in use good too, a
        # wrong new one would go unnoticed. Payments are only ever reported with the one in use.
        tested = store.candidate() if kind == 'webhook.test' else None
        used = tested or (connection if state == store.CONNECTED else None)
        if used is None:
            return Response({'detail': 'No gateway is connected.'}, status=503)
        if not signed(raw, request.headers.get('X-Signature'), used['webhookSecret']):
            return Response({'detail': 'Bad signature.'}, status=400)
        if kind == 'webhook.test':
            return Response({'detail': 'Test received.'})
        # Another system may take payments with the same merchant account.
        if not str(kind).startswith('payment.') or calls.order_of(reference) is None:
            return Response({'detail': 'Not a payment of an order here.'})
        # Always left to the worker, even one that is stopped now: were it done here, requests of InvenTree would wait
        # for the storefront, which waits for InvenTree.
        kept = offload_task(
            REPORT,
            reference, session_id,
            # InvenTree leaves out a task that waits already. Another report of the same payment is news.
            str(request.headers.get('X-Webhook-Id') or '')[:64], group='storefront-payments', force_async=True,
        )
        if not kept:
            return Response({'detail': 'Try again later.'}, status=503)
        return Response({'detail': 'Accepted.'})


class PageView(View):
    """The page to set the connection up on."""

    def get(self, request):
        """Superusers only. The page gets everything else from the addresses above."""
        if not (request.user.is_authenticated and request.user.is_active and request.user.is_superuser):
            return HttpResponseForbidden('Only superusers can see and change the payment connection.')
        html = files(__package__).joinpath('page.html').read_text(encoding='utf-8')
        response = HttpResponse(html.replace('{{csrf}}', get_token(request)))
        response['Cache-Control'] = 'no-store'
        response['X-Frame-Options'] = 'DENY'
        return response


def read_details(data, current):
    """(details, environment, errors by field). A blank secret keeps the one in use, where that is safe."""
    from django.contrib.auth import get_user_model

    errors = {}

    def text(name):
        value = data.get(name)
        return value.strip() if isinstance(value, str) else ''

    def address(name):
        try:
            return clean(text(name))
        except ValueError as error:
            errors[name] = str(error)
            return ''

    gateway_url, storefront_url = address('gatewayUrl'), address('storefrontUrl')
    inventree_url = address('inventreeUrl')
    environment = text('environment').upper()
    if environment not in ('TEST', 'LIVE'):
        errors['environment'] = 'Choose TEST or LIVE.'

    same_gateway = bool(current) and current['gatewayUrl'] == gateway_url
    api_key = text('apiKey')
    if not api_key and same_gateway:
        api_key = current['apiKey']
    elif not api_key:
        errors['apiKey'] = (
            "Enter the API key again: the gateway's address changed, and the saved key is only for the old one."
            if current
            else 'Enter the API key.'
        )
    elif not KEY.match(api_key):
        errors['apiKey'] = 'An API key starts with mk_test_ or mk_live_. Copy it again.'

    secret = text('webhookSecret')
    if not secret and same_gateway:
        secret = current['webhookSecret']
    elif not secret:
        errors['webhookSecret'] = 'Enter the webhook secret.'
    elif not SECRET.match(secret):
        errors['webhookSecret'] = 'A webhook secret starts with whsec_. Copy it again.'

    name = text('reader') or (current or {}).get('readerName', '')
    reader = get_user_model().objects.filter(username=name, is_active=True).first() if name else None
    if reader is None:
        errors['reader'] = 'Enter the name of an active InvenTree user.'

    if errors:
        return None, None, errors
    return (
        {
            'id': uuid.uuid4().hex,
            'gatewayUrl': gateway_url,
            'apiKey': api_key,
            'webhookSecret': secret,
            'storefrontUrl': storefront_url,
            'inventreeUrl': inventree_url,
            'reader': reader.pk,
            'readerName': reader.username,
        },
        environment,
        {},
    )


def changes(before, after, facts):
    """What a save changed, in words, without secrets."""
    who = f'{facts["merchantCode"]}, {facts["environment"]}'
    if not before:
        return f'Connected ({who})'
    labels = {
        'gatewayUrl': 'gateway address',
        'apiKey': 'API key',
        'webhookSecret': 'webhook secret',
        'storefrontUrl': 'storefront address',
        'inventreeUrl': 'InvenTree address',
        'reader': 'storefront user',
    }
    changed = [label for key, label in labels.items() if before[key] != after[key]]
    return f'Changed {", ".join(changed)} ({who})' if changed else f'Saved without changes ({who})'
