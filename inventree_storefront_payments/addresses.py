"""Web addresses: what may be entered, and comparing two."""

import ipaddress
from urllib.parse import urlsplit


def is_nearby(host):
    """This machine or the local network, where http is acceptable."""
    host = (host or '').lower()
    try:
        address = ipaddress.ip_address(host)
        return address.is_private or address.is_loopback
    except ValueError:
        return '.' not in host or host.endswith(('.local', '.internal'))


def clean(value):
    """The address without a trailing slash. Raises ValueError with what is wrong."""
    value = (value or '').strip().rstrip('/')
    try:
        parts = urlsplit(value)
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        parts, port_ok = None, False
    if not port_ok or parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('Enter the whole address, for example https://shop.example.com.')
    if parts.username or parts.password or parts.query or parts.fragment or any(c.isspace() for c in value):
        raise ValueError('Enter only the address: no user name, spaces, ? or #.')
    # Three of them, and the rest, have to fit in one setting of InvenTree.
    if len(value) > 140:
        raise ValueError('The address is too long.')
    if parts.scheme == 'http' and not is_nearby(parts.hostname):
        raise ValueError('Use an https:// address.')
    return value


def within(address, base):
    """Whether an address is a page of the site at `base`."""
    if not isinstance(address, str) or any(c.isspace() or c == '\\' for c in address):
        return False
    try:
        page, site = urlsplit(address), urlsplit(base)
        return (
            (page.scheme, page.hostname, page.port, page.username) == (site.scheme, site.hostname, site.port, None)
            and f'{page.path}/'.startswith(f'{site.path.rstrip("/")}/')
        )
    except ValueError:
        return False


def same(first, second):
    """Whether two addresses lead to the same place."""

    def key(value):
        parts = urlsplit((value or '').strip())
        port = parts.port or {'https': 443, 'http': 80}.get(parts.scheme)
        return parts.scheme, parts.hostname, port, parts.path.rstrip('/'), parts.query

    try:
        return key(first) == key(second)
    except ValueError:
        return False
