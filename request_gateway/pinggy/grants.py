"""The solver's grants: each one solve's way into one route through the entry.

A grant is a user name and password in the entry's address. It holds for one route, on
the exit IP the route was listed with, for the session's domains only, and for 30–1800 s,
never past the route's own end. ``requested`` reads a grant request; ``Grants`` holds the
grants given out, by id, and ends them:

- early, by ``DELETE`` after the solve;
- at their time;
- when their route goes away or shows another exit IP;
- when the tunnel's address changes, since a grant's address names it;
- all of them, when the service stops.

An ended grant closes its open connections. The destinations its browser was refused go
to the refused destinations' log: host and port only, never the password.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

from request_gateway.pinggy.errors import EntryError
from request_gateway.shared.domains import names

GRANT_SECONDS = 600
GRANT_MIN_SECONDS, GRANT_MAX_SECONDS = 30, 1800
# Refused destinations one grant counts: enough to see what a solver needs, and bounded.
MAX_REFUSED = 20


@dataclass
class Grant:
    """One solve's way into one route: its password, domains, end and exit IP."""
    id: str
    password: str
    route: str
    exit_ip: str
    proxy: tuple          # (host, port) of the route's proxy at the route provider
    domains: tuple
    ends: float
    endpoint: tuple       # (host, port) of the tunnel the grant's address names
    writers: set = field(default_factory=set)
    refused: dict = field(default_factory=dict)

    def view(self):
        """What the solver gets: the grant, with its password in ``external_proxy_url``."""
        host, port = self.endpoint
        return {'grant_id': self.id, 'route': self.route, 'exit_ip': self.exit_ip,
                'domains': list(self.domains), 'ends_at': self.ends,
                'external_proxy_url': f'http://{self.id}:{self.password}@{host}:{port}'}

    def note_refused(self, host, port):
        """Count a destination the solver's browser tried and was refused."""
        name = f'{str(host)[:253]}:{port}'
        if name in self.refused or len(self.refused) < MAX_REFUSED:
            self.refused[name] = self.refused.get(name, 0) + 1


def requested(payload):
    """The route id, domains and seconds a grant request (``POST /v1/grants``) asks for."""
    if not isinstance(payload, dict) or not isinstance(payload.get('route'), str):
        raise EntryError('invalid_request', 400)
    domains = names(payload.get('domains'))
    if not domains:
        raise EntryError('invalid_domains', 400)
    seconds = payload.get('seconds', GRANT_SECONDS)
    if type(seconds) is not int or not GRANT_MIN_SECONDS <= seconds <= GRANT_MAX_SECONDS:
        raise EntryError('grant_seconds_must_be_30_to_1800', 400)
    return payload['route'], domains, seconds


class Grants(Mapping):
    """The grants given out, read as a dict by id. ``issue`` adds one; the rest end them."""

    def __init__(self, refused_log, *, wall_clock=time.time):
        """``refused_log``: the file that keeps each ended grant's refused destinations.
        ``wall_clock``: epoch seconds, for the grants' ends and the log's times."""
        self.refused_log = Path(refused_log)
        self.wall_clock = wall_clock
        self._grants = {}

    def __getitem__(self, grant_id):
        return self._grants[grant_id]

    def __iter__(self):
        return iter(self._grants)

    def __len__(self):
        return len(self._grants)

    def issue(self, route, domains, seconds, endpoint):
        """A new grant on ``route``, a listed route as the route provider shows it, for
        ``seconds`` but not past the route's end, in the address of the tunnel at ``endpoint``."""
        proxy = urlsplit(route.get('proxy_url') or '')
        if proxy.scheme != 'http' or not proxy.hostname or not proxy.port or not route.get('exit_ip'):
            raise EntryError('routes_unavailable')
        ends = self.wall_clock() + seconds
        if route.get('ends_at') is not None:
            ends = min(ends, float(route['ends_at']))
        grant = Grant('g' + secrets.token_hex(12), secrets.token_urlsafe(24), route['id'], route['exit_ip'],
                      (proxy.hostname, proxy.port), domains, ends, endpoint)
        self._grants[grant.id] = grant
        return grant

    def revoke(self, grant_id):
        """End a grant now and close its connections; False if there was none."""
        grant = self._grants.pop(grant_id, None)
        if grant is None:
            return False
        if grant.refused:
            # Which destinations the solver's browser tried and was refused: host and port only.
            try:
                with self.refused_log.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps({'at': self.wall_clock(), 'route': grant.route,
                        'domains': list(grant.domains), 'refused': grant.refused}) + '\n')
            except OSError:
                pass
        for writer in tuple(grant.writers):
            writer.close()
        return True

    def prune(self):
        """End grants past their time."""
        now = self.wall_clock()
        self._revoke_where(lambda grant: grant.ends <= now)

    def listed(self, exits):
        """End the grants whose route is not listed on their exit IP. ``exits``: route id ->
        exit IP of every route listed now, as the route stream's snapshot says."""
        self._revoke_where(lambda grant: exits.get(grant.route) != grant.exit_ip)

    def route_moved(self, route_id, exit_ip):
        """End the grants of ``route_id`` that were not granted on ``exit_ip`` (None: gone)."""
        self._revoke_where(lambda grant: grant.route == route_id and grant.exit_ip != exit_ip)

    def tunnel_moved(self, endpoint):
        """End the grants whose address names another tunnel than ``endpoint``."""
        self._revoke_where(lambda grant: grant.endpoint != endpoint)

    def revoke_all(self):
        """End every grant: the service is stopping."""
        self._revoke_where(lambda grant: True)

    def _revoke_where(self, test):
        for grant_id, grant in list(self._grants.items()):
            if test(grant):
                self.revoke(grant_id)
