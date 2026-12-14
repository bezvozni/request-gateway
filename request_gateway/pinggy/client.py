"""Client of the solver's entry: a grant for one solve, and its early end.

``PINGGY_URL`` names the service, e.g. http://pinggy:18886 from the gateway's container.
"""
import os
from urllib.parse import quote

from request_gateway.shared import http_json

DEFAULT_API_URL = 'http://127.0.0.1:18886'


class PinggyClient:
    def __init__(self, api_url=None):
        self.api_url = (api_url or os.environ.get('PINGGY_URL') or DEFAULT_API_URL).rstrip('/')
        self.opener = http_json.opener()

    def call(self, method, path, payload=None, *, timeout=30, template=None):
        """``template``: the path with ``{id}`` for an id, which names the call's span."""
        return http_json.call(self.opener, method, self.api_url + path, payload, timeout=timeout,
                              template=template or path)

    def grant(self, route_id, domains, seconds=600):
        """The solver's way into ``route_id`` through the entry, for one solve:
        ``{grant_id, route, exit_ip, domains, ends_at, external_proxy_url}``.

        Refusals: 503 ``external_bridge_unavailable`` (no tunnel now) or
        ``routes_unavailable``; 404 ``unknown_route`` (the route is not listed)."""
        return self.call('POST', '/v1/grants', {'route': route_id, 'domains': list(domains),
                                                'seconds': int(seconds)})

    def revoke(self, grant_id):
        return self.call('DELETE', '/v1/grants/' + quote(grant_id, safe=''), timeout=10,
                         template='/v1/grants/{id}')

    def status(self):
        return self.call('GET', '/v1/status', timeout=10)
