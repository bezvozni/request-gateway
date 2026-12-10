"""HTTP proxy requests, read the way the route provider's proxy and the solver's entry read them.

Both proxies (``route_provider/vpn_hub/proxy.py`` and ``pinggy/proxy.py``)
take a request head, its Basic credentials and its destination the same way, and refuse
the same way. The realm ``VPN Hub`` in a 407 is part of the protocol: the pinggy tunnel's
health check expects it (AGENTS.md, invariant 6), and ``check.py`` checks this file for it.
"""
import base64
from urllib.parse import urlsplit

# Asks for credentials. Part of the protocol: never rename the realm.
CHALLENGE = 'Proxy-Authenticate: Basic realm="VPN Hub"\r\n'
# Methods an absolute-form request may use; CONNECT opens a tunnel instead.
METHODS = ('GET', 'POST', 'HEAD', 'PUT', 'DELETE', 'PATCH', 'OPTIONS')
# Headers for this proxy only: not sent on.
HOP_HEADERS = ('proxy-authorization', 'proxy-connection', 'connection')


class ProxyRequest:
    """One request head a client sent a proxy: its request line, lines and headers.

    A malformed request line raises ``ValueError``; a proxy refuses it with 403."""

    def __init__(self, raw):
        self.lines = raw.decode('latin-1').split('\r\n')
        self.method, self.target, self.version = self.lines[0].split(' ', 2)
        self.headers = {}
        for line in self.lines[1:]:
            if ':' in line:
                key, value = line.split(':', 1)
                self.headers[key.lower()] = value.strip()

    def credentials(self):
        """``(user, password)`` of the Basic proxy credentials, or None when there are
        none. Credentials that do not decode raise ``ValueError``."""
        auth = self.headers.get('proxy-authorization', '').split(' ', 1)
        if len(auth) != 2 or auth[0].lower() != 'basic':
            return None
        username, _, password = base64.b64decode(auth[1], validate=True).decode().partition(':')
        return username, password

    def destination(self):
        """``(host, port, parts)`` the request goes to, ``parts`` its ``urlsplit``; None
        for a request a proxy does not carry: not ``http://``, with user info, or a method
        outside ``METHODS``. CONNECT defaults to port 443, the rest to 80."""
        if self.method == 'CONNECT':
            parts = urlsplit('//' + self.target)
            return parts.hostname, parts.port or 443, parts
        parts = urlsplit(self.target)
        if parts.scheme != 'http' or parts.username or self.method not in METHODS:
            return None
        return parts.hostname, parts.port or 80, parts

    def forwarded(self, target, extra=''):
        """The head to send on: the request line names ``target``, the proxy's own headers
        are dropped, ``extra`` header lines follow, and the connection closes after it."""
        kept = [line for line in self.lines[1:] if line and line.split(':', 1)[0].lower() not in HOP_HEADERS]
        return (f'{self.method} {target} {self.version}\r\n' + '\r\n'.join(kept)
                + '\r\n' + extra + 'Connection: close\r\n\r\n').encode('latin-1')


def refusal(status):
    """The answer that refuses a request with ``status``; a 407 asks for credentials."""
    extra = CHALLENGE if status == 407 else ''
    return f'HTTP/1.1 {status} Proxy Error\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n'.encode()


async def refuse(writer, status):
    """Send the refusal; a client that already left is no error."""
    writer.write(refusal(status))
    try:
        await writer.drain()
    except OSError:
        pass
