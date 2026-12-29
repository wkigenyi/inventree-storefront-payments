"""The plugin's addresses. Superusers set the connection up; the storefront's own user reads it."""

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

from . import store
from .addresses import clean, is_nearby
from .checks import Run, webhook_address

logger = logging.getLogger('inventree')

ACCOUNT_NAME = re.compile(r'^[a-z0-9][a-z0-9-]{0,39}$')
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
                'gatewayUrl', 'storefrontUrl', 'accountName', 'merchantCode', 'environment', 'testedAt', 'testedBy'
            )
        }
        shown['reader'] = connection['readerName']
        shown['apiKey'] = hint(connection['apiKey'])
        shown['webhookSecret'] = hint(connection['webhookSecret'])
        shown['webhookUrl'] = webhook_address(connection)
    return {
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
    """The connection itself, for the storefront. Removing it is for superusers."""

    def get_permissions(self):
        """Any signed-in user may ask for the state; the rest depends on who they are."""
        return [IsAuthenticated()] if self.request.method == 'GET' else [IsSuperuser()]

    def get(self, request):
        """Secrets only for the user named in the connection, and only with an API token."""
        if not request.is_secure() and not is_nearby(request.get_host().rsplit(':', 1)[0].strip('[]')):
            return Response({'detail': 'Use https to read the connection.'}, status=403)
        state, connection, removed = store.state()
        candidate = store.candidate()
        by_token = request.auth is not None

        def reads(details):
            return bool(details) and by_token and details['reader'] == request.user.pk

        if connection and not reads(connection) and not reads(candidate):
            return Response({'detail': 'This user is not the one the storefront reads the connection as.'}, status=403)
        answer = {'state': state, 'removed': removed, 'connection': None, 'candidate': None}
        if reads(connection):
            answer['connection'] = {
                key: connection[key]
                for key in (
                    'id', 'gatewayUrl', 'apiKey', 'webhookSecret', 'storefrontUrl', 'accountName', 'merchantCode',
                    'environment',
                )
            }
        if reads(candidate):
            answer['candidate'] = {key: candidate[key] for key in ('id', 'webhookSecret', 'expiresAt')}
        return Response(answer)

    def delete(self, request):
        """Payments are off from now on."""
        store.remove(request.user.username)
        logger.info('Storefront payments: connection removed by user %s', request.user.pk)
        return Response(describe())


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
    environment = text('environment').upper()
    if environment not in ('TEST', 'LIVE'):
        errors['environment'] = 'Choose TEST or LIVE.'

    account = text('accountName').lower()
    if account and (not ACCOUNT_NAME.match(account) or account == 'default'):
        errors['accountName'] = 'Use lower case letters, digits and dashes.'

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
            'accountName': account,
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
        'accountName': 'account name',
        'reader': 'storefront user',
    }
    changed = [label for key, label in labels.items() if before[key] != after[key]]
    return f'Changed {", ".join(changed)} ({who})' if changed else f'Saved without changes ({who})'
