"""The route table of the route provider: the routes providers send, which
of them are listed, and the next one for anyone who asks.

``Provider`` is one route as the Hub watches it. ``RouteTable`` takes each provider's
whole list (``PUT /v1/providers/<name>/routes``), retires a route that is gone, past its
end or whose provider went silent, lists the healthy routes, and hands them out round
robin by source, the routes of short-lived services first. Nobody holds a
route. ``VPNHub`` (``server.py``) is built from this and the Hub's other parts.
"""
import asyncio
from dataclasses import dataclass, field
import ipaddress
import re
import time
from urllib.parse import urlsplit

from request_gateway.shared import jsonlog
from request_gateway.shared.domains import names

# Providers send their whole list of routes: PUT /v1/providers/<name>/routes, every
# 15 s and at once on a change (route_provider/providers/supervisor.py). The route provider keeps none
# of it on disk. It forgets a provider not heard for PROVIDER_SILENCE_SECONDS (four
# missed sends), and after a start it says ``ready: false`` for PROVIDER_GRACE_SECONDS
# (two sends), while the providers send again.
PROVIDER_SILENCE_SECONDS = 60
PROVIDER_GRACE_SECONDS = 30
MAX_PUSHED_ROUTES = 1000
# What a provider says about a route: the rest (checks, ping, listing) is the route
# provider's own. ``exit_ip``: the exit the provider found; the route is listed only on it.
PUSHED_FIELDS = frozenset({'id', 'upstream', 'pool', 'exit_ip', 'ends_at'})
PROVIDER_NAME = re.compile(r'[a-z0-9_-]{1,40}')
# A route id is the proxy's user name: no ':' and nothing to escape.
ROUTE_ID = re.compile(r'[A-Za-z0-9_.-]{1,80}')


class VPNHubError(Exception):
    def __init__(self, code, status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class Provider:
    config: dict
    healthy: bool = False
    exit_ip: str | None = None
    error: str | None = None
    generation: int = 1
    connections: int = 0
    checked_at: float = 0
    next_check_at: float | None = None
    # Checked at least once: ``ready`` waits for every route's first check.
    initialized: bool = False
    latency_ms: int | None = None
    speed: dict = field(default_factory=dict)
    checks: dict = field(default_factory=dict)
    # Missing from its provider's latest list, past its end, or its provider went
    # silent: no longer offered or watched.
    retired: bool = False
    # Open proxy connections on the route: closed when it changes.
    writers: set = field(default_factory=set)
    # The route's end when its provider gives one (a Tor circuit); None: no end.
    ends: float | None = None

    @property
    def id(self):
        return self.config['id']

    @property
    def service(self):
        return self.config.get('service', self.id)

    @property
    def upstream(self):
        return self.config['upstream']


class RouteTable:
    """The intake, listing and handout of ``VPNHub``'s routes. A new route is checked by
    ``watch_provider`` (``health.py``) before it is listed."""

    def validate_provider(self, item):
        endpoint = urlsplit(item['upstream'])
        if endpoint.scheme not in ('http', 'socks5', 'socks5h') or not endpoint.port:
            raise ValueError('invalid_upstream')
        host = endpoint.hostname or ''
        try:
            addr = ipaddress.ip_address(host)
            allowed = addr.is_loopback or (
                self.allow_private_upstreams and addr.is_private and not addr.is_unspecified and not addr.is_multicast
            )
            if not allowed:
                raise ValueError('upstream_must_be_loopback')
        except ValueError as exc:
            if str(exc) == 'upstream_must_be_loopback':
                raise
            # Single-label container service names (e.g. "psiphon", "hide-me") are allowed only when opted in.
            if not (self.allow_private_upstreams and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}', host)):
                raise ValueError('upstream_must_be_loopback') from None

    def apply_pushed_routes(self, name, items):
        """Make ``items`` the whole list of provider ``name``'s routes, or raise and
        change nothing.

        A route missing from the list is removed, and a route whose upstream or exit
        changed is a new route: their connections close the way an exit-IP change closes
        them. A route that keeps both keeps its checks and its connections. A route
        already past its ``ends_at`` is not taken. Returns what changed."""
        if not isinstance(name, str) or not PROVIDER_NAME.fullmatch(name):
            raise VPNHubError('invalid_provider', 400)
        if not isinstance(items, list) or len(items) > MAX_PUSHED_ROUTES:
            raise VPNHubError('invalid_routes', 400)
        now = time.time()
        owned = self.pushed.get(name, {}).get('ids', set())
        fresh = {}
        for entry in items:
            config, ends = self.pushed_route(name, entry)
            route_id = config['id']
            if route_id in fresh:
                raise VPNHubError('duplicate_route_id', 400)
            if route_id in self.providers and route_id not in owned:
                raise VPNHubError('route_id_taken', 409)
            if ends is None or ends > now:
                fresh[route_id] = config, ends
        result = {'added': 0, 'removed': 0, 'changed': 0, 'updated': 0}
        for route_id in sorted(owned - fresh.keys()):
            provider = self.providers.get(route_id)
            if provider is not None:
                self.retire_provider(provider)
                result['removed'] += 1
        added = []
        for route_id, (config, ends) in fresh.items():
            current = self.providers.get(route_id) if route_id in owned else None
            if current is not None and current.config == config and current.ends == ends:
                continue
            if (current is not None and current.upstream == config['upstream']
                    and current.config.get('discovery_exit_ip') == config.get('discovery_exit_ip')):
                # A new pool or end: the same route.
                current.config, current.ends = config, ends
                result['updated'] += 1
                continue
            if current is not None:
                self.retire_provider(current, 'route_changed')
                result['changed'] += 1
            else:
                result['added'] += 1
            provider = Provider(config, ends=ends)
            self.providers[route_id] = provider
            added.append(provider)
            self.telemetry.changed(name, 'added')
        self.pushed[name] = {'ids': set(fresh), 'heard_at': now}
        for provider in added:
            self.watch_route(provider)
        if any(result.values()):
            self.route_stream.poke()
            self.schedule_check_save()
            jsonlog.event('hub', 'provider_routes', provider=name, **result, routes=len(fresh))
        return result

    def pushed_route(self, name, entry):
        """One route as provider ``name`` sent it: (the route's config, its end or None)."""
        if not isinstance(entry, dict) or not {'id', 'upstream'} <= set(entry) <= PUSHED_FIELDS:
            raise VPNHubError('invalid_route', 400)
        route_id, upstream = entry['id'], entry['upstream']
        if not isinstance(route_id, str) or not ROUTE_ID.fullmatch(route_id):
            raise VPNHubError('invalid_route_id', 400)
        config = {'id': route_id, 'service': name, 'upstream': upstream}
        pool = entry.get('pool')
        if pool is not None:
            if not isinstance(pool, str) or not ROUTE_ID.fullmatch(pool):
                raise VPNHubError('invalid_pool', 400)
            config['pool'] = pool
        exit_ip = entry.get('exit_ip')
        if exit_ip is not None:
            try:
                config['discovery_exit_ip'] = str(ipaddress.ip_address(exit_ip))
            except (TypeError, ValueError):
                raise VPNHubError('invalid_exit_ip', 400) from None
        ends = entry.get('ends_at')
        if ends is not None and (isinstance(ends, bool) or not isinstance(ends, (int, float))):
            raise VPNHubError('invalid_ends_at', 400)
        try:
            if not isinstance(upstream, str):
                raise ValueError('invalid_upstream')
            self.validate_provider(config)
        except ValueError as exc:
            code = str(exc) if str(exc) == 'upstream_must_be_loopback' else 'invalid_upstream'
            raise VPNHubError(code, 400) from None
        return config, ends

    def forget_silent_providers(self, now=None):
        """Drop the routes of a provider not heard for ``provider_silence_seconds``.

        A stopped or broken provider sends nothing: its routes go as if it had sent an
        empty list. When it sends again, they come back as new routes."""
        now = time.time() if now is None else now
        limit = float(self.config.get('provider_silence_seconds', PROVIDER_SILENCE_SECONDS))
        for name, heard in list(self.pushed.items()):
            if now - heard['heard_at'] < limit:
                continue
            del self.pushed[name]
            for route_id in sorted(heard['ids']):
                provider = self.providers.get(route_id)
                if provider is not None:
                    self.retire_provider(provider, 'provider_silent')
            jsonlog.event('hub', 'provider_silent', provider=name, routes=len(heard['ids']))

    def retire_provider(self, provider, reason='route_removed'):
        if self.providers.get(provider.id) is provider:
            del self.providers[provider.id]
            self.telemetry.changed(provider.service, 'ended', reason)
        owner = self.pushed.get(provider.service)
        if owner is not None:
            owner['ids'].discard(provider.id)
        provider.retired = True
        provider.healthy = False
        provider.error = reason
        self.changed(provider)

    def watch_route(self, provider):
        if self.stop_event.is_set() or not provider.config.get('enabled', True):
            return
        self.tasks.append(asyncio.create_task(self.watch_provider(provider)))

    def changed(self, provider):
        """A route's exit or transport changed: its open connections end.

        Nobody holds a route, so nothing else ends: its clients see their connections close,
        and the session manager and the solver's entry see the route gone or with
        another exit IP in the route stream or when they read the routes."""
        provider.generation += 1
        self.route_stream.poke()
        for writer in tuple(provider.writers):
            writer.close()

    def prune(self):
        """End routes past their ``ends_at`` (Tor circuits) and forget silent providers."""
        now = time.time()
        for provider in list(self.providers.values()):
            if provider.ends is not None and provider.ends <= now:
                self.retire_provider(provider, 'route_ended')
        self.forget_silent_providers(now)

    def route(self, route_id):
        """A listed route: one that ``next`` may give and the proxy carries."""
        provider = self.providers.get(route_id)
        if (provider is None or not provider.healthy or provider.retired
                or not provider.config.get('enabled', True) or not provider.config.get('auto_select', True)
                or provider.ends is not None and provider.ends <= time.time()):
            return None
        return provider

    def route_view(self, provider):
        """A route as clients see it. ``ends_at``: the route's end, if it has one.

        ``proxy_url`` is what a client on this host uses: the published proxy port.
        A client in the route provider's own network rewrites it (``VPNHubClient``)."""
        port = self.published_proxy_port or self.config.get('proxy_port', 18888)
        return {'id': provider.id, 'service': provider.service, 'exit_ip': provider.exit_ip,
                'latency_ms': provider.latency_ms, 'ends_at': provider.ends,
                'proxy_url': f'http://{provider.id}@127.0.0.1:{port}'}

    @staticmethod
    def by_ping(routes):
        return sorted(routes, key=lambda p: (p.latency_ms is None, p.latency_ms or 0, p.id))

    def observed_routes(self):
        """The table for the stream, which compares it every second; the routes'
        lives are measured on the same comparison."""
        listing = self.routes()
        self.lifetimes.observe(listing['routes'])
        return listing

    def by_life(self, routes):
        """Routes of services whose routes live shortest first, then lowest ping.

        A service's life is the median the Hub saw; a service without enough lives seen
        goes after all that have them. Each service's median is taken once per call, not
        once per route: with 3,000 routes it was half the time of ``next``."""
        lives = {}
        for provider in routes:
            if provider.service not in lives:
                median = self.lifetimes.median(provider.service)
                lives[provider.service] = float('inf') if median is None else median
        return sorted(routes, key=lambda p: (lives[p.service], p.latency_ms is None, p.latency_ms or 0, p.id))

    def routes(self):
        """The routes that carry traffic now, lowest ping first.

        ``ready`` is false until every route had its first check, and for
        ``provider_grace_seconds`` after a start, while the providers send their lists
        again: until then a route missing here may just not be sent or checked yet."""
        self.prune()
        listed = [p for p in self.providers.values() if self.route(p.id) is p]
        grace = float(self.config.get('provider_grace_seconds', PROVIDER_GRACE_SECONDS))
        ready = (time.time() - self.started_at >= grace
                 and all(p.initialized for p in self.providers.values() if p.config.get('enabled', True)))
        return {'ready': ready, 'routes': [self.route_view(p) for p in self.by_ping(listed)]}

    @staticmethod
    def route_parameters(payload):
        if not isinstance(payload, dict):
            raise VPNHubError('invalid_request', 400)
        domains = names(payload.get('domains'))
        if domains is None:
            raise VPNHubError('invalid_domains', 400)
        exclude = payload.get('exclude') or []
        # Route ids, services or exit IPs the client does not want now; the Hub stays
        # unaware of why (D-118).
        if (not isinstance(exclude, (list, tuple)) or len(exclude) > 256
                or any(not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', v) for v in exclude)):
            raise VPNHubError('invalid_exclude', 400)
        source = payload.get('source')
        if source is not None and (not isinstance(source, str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', source)):
            raise VPNHubError('invalid_source', 400)
        # Other keys are ignored, so older clients keep working: ``external`` (a grant for
        # the solver) is the pinggy service's now.
        return {'domains': domains, 'exclude': frozenset(exclude), 'source': source}

    def route_sources(self, parameters):
        """The sources to try for a request, in order: the route provider's choice.

        A client may name a source; otherwise ``source_order`` chooses by the request's
        domains (D-153, kept by D-155). 'vpn', every route of no other source, is the
        default."""
        requested = parameters['source']
        if requested is not None:
            if requested != 'vpn' and requested not in self.sources:
                raise VPNHubError('unknown_source', 400)
            return (requested,)
        if self.source_order is None:
            return ('vpn',)
        order = tuple(name for name in self.source_order(parameters['domains'])
                      if name == 'vpn' or (name in self.sources and name not in parameters['exclude']))
        return order or ('vpn',)

    def source_of(self, provider):
        """The source a route belongs to: the one that names its provider, else 'vpn'."""
        for name, providers in self.sources.items():
            if provider.service in providers:
                return name
        return 'vpn'

    async def next_route(self, payload):
        """The next route for anyone who asks. Nothing is held, renewed or released:
        a client uses the route as long as it likes; the session manager keeps its own
        sessions of a site on different IPs. When one source has nothing, the next one in
        the route provider's order is asked."""
        try:
            parameters = self.route_parameters(payload)
            self.prune()
            order = self.route_sources(parameters)
            for index, name in enumerate(order):
                try:
                    route = self.next_listed_route(name, parameters['exclude'])
                except VPNHubError as error:
                    if index + 1 == len(order) or error.status == 400:
                        raise
                else:
                    self.telemetry.handed_out(route['service'])
                    return route
        except VPNHubError as error:
            self.telemetry.handed_out(error=error.code)
            raise

    def next_listed_route(self, source, excluded):
        """Round robin over a source's listed routes, then again. In a round the routes
        of short-lived services go first, then the rest; each from the lowest ping:
        routes that will not live long are used before they go, long-lived ones later.

        A route whose id, provider or exit IP is in ``excluded`` is skipped."""
        candidates = [p for p in self.providers.values() if self.route(p.id) is p
                      and self.source_of(p) == source and not {p.id, p.service, p.exit_ip} & excluded]
        if not candidates:
            raise VPNHubError('no_healthy_provider')
        candidates = self.by_life(candidates)
        fresh = [p for p in candidates if p.id not in self.given]
        if not fresh:
            # Every route had its turn: again from the lowest ping.
            self.given.difference_update(p.id for p in self.providers.values()
                                         if self.source_of(p) == source)
            fresh = candidates
        self.given.add(fresh[0].id)
        return self.route_view(fresh[0])
