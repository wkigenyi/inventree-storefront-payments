"""Where the connection is kept: encrypted values in this plugin's own settings.

InvenTree lets any staff user change a plugin's settings through its API, and stores them as plain
text. So each value is encrypted and authenticated with a key derived from InvenTree's SECRET_KEY,
and the settings refuse any other value. Should one get in some other way (straight into the
database, or a new SECRET_KEY), it can't be opened and the state is LOCKED: payments are off.
"""

import base64
import contextlib
import hashlib
import hmac
import json
import time

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CONNECTION = 'CONNECTION'
CANDIDATE = 'CANDIDATE'
HISTORY = 'HISTORY'
SHOP = 'SHOP'
CHECKOUT = 'CHECKOUT'
AREAS = 'AREAS'

NOT_CONNECTED = 'NOT_CONNECTED'
CONNECTED = 'CONNECTED'
LOCKED = 'LOCKED'

# InvenTree keeps at most this many characters in a setting.
MAX_LENGTH = 2000
HISTORY_ENTRIES = 10
PRIVACY = 'storefront_shop_privacy'
# How long a test may take. After that its candidate is worth nothing.
CANDIDATE_SECONDS = 120
SHOP_DEFAULTS = {
    'enabled': False, 'name': '', 'phone': '', 'email': '', 'lowStock': 5, 'changedAt': None, 'changedBy': '',
}

CHECKOUT_DEFAULTS = {
    'address': '', 'keyHash': '', 'keyAt': None, 'holdMinutes': 30, 'perVisitor': 20, 'perPhone': 3, 'perShop': 50,
    'pickup': True, 'pickupPlace': '', 'emails': True,
    # The InvenTree company that online orders are for.
    'customer': None,
}


class Locked(Exception):
    """The stored value can't be opened."""


class Busy(Exception):
    """Someone else's test is running."""


class TooLong(Exception):
    """The details don't fit in a setting."""


def _config():
    from plugin.registry import registry

    from .plugin import SLUG

    return registry.get_plugin_config(SLUG)


def active():
    """Whether the plugin is switched on. A worker may still have its code when it isn't."""
    config = _config()
    return bool(config and config.active)


def _derived(purpose):
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=f'storefront-payments:v1:{purpose}'.encode()
    ).derive(str(settings.SECRET_KEY).encode())


def _fernet(key):
    # The setting's name is part of the key, so one setting's value can't be put in another's place.
    return Fernet(base64.urlsafe_b64encode(_derived(key)))


def keyed(purpose, value):
    """A hash that only this InvenTree can make, in hexadecimal."""
    return hmac.new(_derived(purpose), str(value).encode(), hashlib.sha256).hexdigest()


def _row(key):
    # Not through get_setting: that may answer from a cache, and another process may have changed it.
    from plugin.models import PluginSetting

    return PluginSetting.objects.filter(plugin=_config(), key=key).first()


def _read(key):
    row = _row(key)
    if row is None or not row.value:
        return None
    try:
        return json.loads(_fernet(key).decrypt(row.value.encode()))
    except (InvalidToken, ValueError) as error:
        raise Locked from error


def _write(key, data):
    from plugin.models import PluginSetting

    # Nothing (None) is encrypted too: an empty value can come from anyone.
    value = _fernet(key).encrypt(json.dumps(data, separators=(',', ':')).encode()).decode()
    if len(value) > MAX_LENGTH:
        raise TooLong
    row = _row(key) or PluginSetting(plugin=_config(), key=key)
    row.value = value
    row.save()


def refuse_outside_change(key, value):
    """The settings' validator: only a value encrypted by this plugin, for this setting, is accepted.

    It doesn't ask who is writing: InvenTree can load a plugin's modules more than once, so a note
    kept in one of them may not be seen here.
    """
    if value:
        with contextlib.suppress(InvalidToken, ValueError):
            _fernet(key).decrypt(str(value).encode())
            return
    else:
        # InvenTree creates the empty rows itself.
        row = _row(key)
        if row is None or not row.value:
            return
    raise ValidationError('Change this on the Storefront payments page.')


@contextlib.contextmanager
def exclusive():
    """One change at a time, in every process."""
    from plugin.models import PluginConfig

    with transaction.atomic():
        PluginConfig.objects.select_for_update().get(pk=_config().pk)
        yield


def state():
    """(state, connection or None, whether it was removed on purpose)."""
    try:
        stored = _read(CONNECTION)
        history = _read(HISTORY)
    except Locked:
        return LOCKED, None, False
    if stored is None:
        # Emptied behind our back: there was a connection once.
        return (LOCKED if history else NOT_CONNECTED), None, False
    # Without InvenTree's address it was made by version 0.1, whose storefront read the key itself.
    if stored.get('removed') or not stored.get('inventreeUrl'):
        return NOT_CONNECTED, None, True
    return CONNECTED, stored, False


def candidate():
    """The connection being tested now, or None."""
    try:
        found = _read(CANDIDATE)
    except Locked:
        return None
    return found if found and found['expiresAt'] > time.time() else None


def begin(details):
    """Puts details up for testing."""
    with exclusive():
        if candidate():
            raise Busy
        _write(CANDIDATE, {**details, 'expiresAt': int(time.time()) + CANDIDATE_SECONDS})


def end(connection_id):
    """The test is over. Leaves a later test alone."""
    with exclusive():
        current = candidate()
        if current is None or current['id'] == connection_id:
            _write(CANDIDATE, None)


def promote(connection_id, facts, by, what):
    """Makes the tested details the connection in use. False when the test took too long."""
    with exclusive():
        current = candidate()
        if current is None or current['id'] != connection_id:
            return False
        current.pop('expiresAt')
        _write(CONNECTION, {**current, **facts})
        _write(CANDIDATE, None)
        _log(by, what)
        return True


def update_facts(connection_id, facts):
    """Records a later test of the connection in use."""
    with exclusive():
        found, connection, _ = state()
        if found == CONNECTED and connection['id'] == connection_id:
            _write(CONNECTION, {**connection, **facts})


def remove(by):
    """Removes the connection; payments are off from now on."""
    with exclusive():
        _write(CONNECTION, {'removed': True})
        _write(CANDIDATE, None)
        _log(by, 'Removed the connection')


def shop():
    """The online shop's settings. Off until someone switches it on, and when they can't be opened."""
    try:
        stored = _read(SHOP) or {}
    except Locked:
        stored = {}
    return {**SHOP_DEFAULTS, **stored}


def save_shop(changed):
    """Changes some of the online shop's settings.

    Not told in the history: that is the connection's, and `state` takes a history without a
    connection for one that was tampered with.
    """
    with exclusive():
        _write(SHOP, {**shop(), **changed})


def privacy():
    """What the business tells buyers about their details: `{text, at}`. Empty until it is written."""
    sealed = (_metadata() or {}).get(PRIVACY)
    try:
        return json.loads(_fernet(PRIVACY).decrypt(sealed.encode())) if sealed else {'text': '', 'at': None}
    except (InvalidToken, ValueError, AttributeError):
        # Changed by someone else. The shop then shows its standard text.
        return {'text': '', 'at': None}


def save_privacy(text):
    """Kept on the plugin's own record, because it is too long for a setting. Sealed, so only this page changes it."""
    from plugin.models import PluginConfig

    with exclusive():
        if text == privacy()['text']:
            return
        data = json.dumps({'text': text, 'at': int(time.time())}).encode()
        metadata = {**(_metadata() or {}), PRIVACY: _fernet(PRIVACY).encrypt(data).decode()}
        # Not save(): that makes InvenTree load all plugins again.
        PluginConfig.objects.filter(pk=_config().pk).update(metadata=metadata)


def _metadata():
    """From the database: another process may have changed it."""
    from plugin.models import PluginConfig

    return PluginConfig.objects.filter(pk=_config().pk).values_list('metadata', flat=True).first()


def checkout():
    """How the online shop takes orders."""
    try:
        stored = _read(CHECKOUT) or {}
    except Locked:
        stored = {}
    return {**CHECKOUT_DEFAULTS, **stored}


def save_checkout(changed):
    """Changes some of how the online shop takes orders."""
    with exclusive():
        _write(CHECKOUT, {**checkout(), **changed})


def areas():
    """Where the online shop delivers: `[{id, name, fee}]`."""
    try:
        return _read(AREAS) or []
    except Locked:
        return []


def save_areas(wanted):
    """Replaces the delivery areas. One that keeps its name keeps its id."""
    with exclusive():
        known = {area['name'].casefold(): area['id'] for area in areas()}
        used = max(known.values(), default=0)
        kept = []
        for area in wanted:
            number = known.get(area['name'].casefold())
            if number is None:
                number = used = used + 1
            kept.append({'id': number, **area})
        _write(AREAS, kept)


def history():
    """The latest changes, newest first."""
    try:
        return _read(HISTORY) or []
    except Locked:
        return []


def _log(by, what):
    entries = [{'at': int(time.time()), 'by': by[:60], 'what': what[:120]}, *history()][:HISTORY_ENTRIES]
    while True:
        try:
            return _write(HISTORY, entries)
        except TooLong:
            entries.pop()
