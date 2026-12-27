"""Resource readiness bound to one route and its exit IP.

The session manager takes the route and hands it in. Nobody holds a route: the
session checks that its route is still listed with the same exit IP and proxy before
and after every step, and nothing is released at the end. A session opens once
(``open_async``), solving a CAPTCHA if the page asks for one, and closes once
(``close_async``); a re-solve opens a new session on the same route and context.

A solve is the span ``challenge solve`` (site, service, protection, outcome) and leaves
its ``solve`` report, which the session service counts (D-156).
"""
import asyncio
import inspect
import ipaddress
import math
import re
import threading
import time
from urllib.parse import urlsplit

from opentelemetry import trace

from request_gateway.route_provider.vpn_hub.client import VPNHubClient
from request_gateway.human_emulator.errors import reported_provider_error
from request_gateway.session_manager.errors import error_code
from request_gateway.shared.aio import complete
from request_gateway.shared.domains import under_any

_TRACER = trace.get_tracer(__name__)


class ResourceSessionError(RuntimeError):
    def __init__(self, code, *, rejection=None):
        self.code = code
        # Why the page was not accepted: ``{'reason': ..., 'status': ...}``, never its text.
        self.rejection = rejection
        super().__init__(code)


def _epoch(value):
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ResourceSessionError('session_deadline_invalid')
    return value


class ResourceSession:
    """Return a context only after the adapter has accepted its target response.

    Adapter callbacks may be synchronous or asynchronous. Async callbacks stay on
    their owning event loop. Only one lifecycle operation may run on a handle at a time.
    """

    def __init__(self, resource, *, adapter, route, hub=None, grants=None, context=None,
                 solve_challenges=False, ttl_seconds=900, clock=time.monotonic, wall_clock=time.time):
        if not isinstance(resource, str) or not resource.strip() or len(resource) > 256:
            raise ValueError('resource_invalid')
        target = urlsplit(adapter.target_url)
        if (target.scheme != 'https' or not target.hostname or target.username or target.password
                or target.port not in (None, 443) or target.fragment):
            raise ValueError('resource_target_invalid')
        if not isinstance(adapter.identity, str) or not adapter.identity:
            raise ValueError('resource_adapter_identity_required')
        host = target.hostname.encode('idna').decode()
        if not adapter.domains or not under_any(host, adapter.domains):
            raise ValueError('resource_target_not_allowed')
        self.resource, self.adapter = resource, adapter
        self.hub = hub if hub is not None else VPNHubClient()
        # The solver's grants: the pinggy service's client, which the gateway gives.
        # None: a CAPTCHA here cannot be solved.
        self.grants = grants
        self.route, self._context = route, context
        # A borrowed context (a re-solve's) stays the caller's: closing the session leaves it open.
        self._owns_context = context is None
        self.solve_challenges = solve_challenges
        self.ttl_seconds = ttl_seconds
        self.clock, self.wall_clock = clock, wall_clock
        self._operation_lock = threading.Lock()
        self._binding = None  # the route id, exit IP and proxy the session opened on
        self._ready, self._opened, self._closed = False, False, False
        self._expires_at, self._deadline = 0, 0
        self.checked_at, self.reason = None, None
        self._managed = None
        self._solve_started = False
        # The solve's service, protection, seconds, outcome and error code; None: no solve.
        self.solve = None

    def __repr__(self):
        return f'<ResourceSession ready={self.status["ready"]} closed={self._closed}>'

    @property
    def challenge_status(self):
        return dict(started=self._solve_started,
                    attempted=self._managed is not None and self._managed.attempted,
                    solver_ready=self._managed is not None and self._managed.ready)

    @property
    def remaining_seconds(self):
        if not self._ready or self._closed:
            return 0.0
        return self.operation_remaining_seconds

    @property
    def operation_remaining_seconds(self):
        if not self._opened or self._closed:
            return 0.0
        return max(0.0, min(self._deadline-self.clock(), self._expires_at-self.wall_clock()))

    @property
    def status(self):
        remaining = self.remaining_seconds
        live = remaining > 0
        return dict(resource=self.resource, ready=live,
                    route=(self.route or {}).get('id'),
                    checked_at=self.checked_at, expires_at=self._expires_at or None,
                    target_accepted=True if live else None, reason=self.reason,
                    remaining_seconds=remaining)

    @property
    def context(self):
        if not self.status['ready']:
            raise ResourceSessionError('resource_session_not_ready')
        return self._context

    async def _call(self, function, *args, **kwargs):
        if inspect.iscoroutinefunction(function):
            return await function(*args, **kwargs)
        value = await asyncio.to_thread(function, *args, **kwargs)
        return await value if inspect.isawaitable(value) else value

    async def _adapter_call(self, name, *args):
        try:
            limiter = getattr(self.adapter, 'limit_remaining', None)
            if self._opened and name in ('observe_ip', 'validate') and limiter is not None:
                await self._call(limiter, self._context, self.operation_remaining_seconds)
            return await self._call(getattr(self.adapter, name), *args)
        except ResourceSessionError:
            raise
        except Exception:
            # Callbacks may include private cookies or signed URLs in error text.
            raise ResourceSessionError('resource_adapter_'+name+'_failed') from None

    async def _operate(self, operation):
        if not self._operation_lock.acquire(blocking=False):
            raise ResourceSessionError('resource_session_busy')
        # Shield the whole operation so cancellation cannot lose an opened context
        # before the handle has recorded it for cleanup.
        try:
            return await complete(operation())
        except BaseException:
            try:
                await complete(self._close_impl())
            except Exception:
                pass  # Retain the original failure, including unsettled paid outcomes.
            raise
        finally:
            self._operation_lock.release()

    def _remaining(self):
        if self._closed or self.clock() >= self._deadline or self.wall_clock() >= self._expires_at:
            raise ResourceSessionError('resource_session_expired')

    async def _context_binding(self):
        if self._context is None:
            raise ResourceSessionError('resource_context_missing')
        bound = await self._adapter_call('validate_context', self._context, self.route)
        if bound is not True:
            raise ResourceSessionError('resource_context_binding_invalid')

    def _limit(self, expires_at):
        expires_at = _epoch(expires_at)
        self._expires_at = min(self._expires_at, expires_at) if self._expires_at else expires_at
        remaining = self._expires_at - self.wall_clock()
        self._deadline = min(self._deadline, self.clock()+remaining) if self._deadline else self.clock()+remaining
        self._remaining()

    def _route_binding(self, route):
        try:
            route_id = route['id']
            if not isinstance(route_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', route_id):
                raise ValueError()
            proxy = route['proxy_url']
            if not isinstance(proxy, str) or not proxy:
                raise ValueError()
            end = route.get('ends_at')
            # A route has no end unless its source gives one (a Tor circuit): this
            # session's operations are bounded by its own window instead.
            return dict(route=route_id, exit_ip=str(ipaddress.ip_address(route['exit_ip'])), proxy_url=proxy,
                        expires_at=self.wall_clock() + self.ttl_seconds if end is None else _epoch(end))
        except (KeyError, ValueError, TypeError):
            raise ResourceSessionError('resource_route_invalid') from None

    async def _live(self):
        """The route is still listed, with the same exit IP and proxy."""
        self._remaining()
        live = await self._call(self.hub.route, self._binding['route'])
        if live is None:
            raise ResourceSessionError('resource_route_gone')
        observed = self._route_binding(live)
        if any(observed[k] != self._binding[k] for k in ('route', 'exit_ip')):
            raise ResourceSessionError('resource_route_changed')
        if observed['proxy_url'] != self._binding['proxy_url']:
            raise ResourceSessionError('resource_proxy_changed')
        self._limit(min(self._binding['expires_at'], observed['expires_at']))

    async def _ip(self):
        actual = await self._adapter_call('observe_ip', self._context)
        try:
            actual = str(ipaddress.ip_address(actual))
        except (TypeError, ValueError):
            raise ResourceSessionError('resource_ip_invalid') from None
        if actual != self._binding['exit_ip']:
            raise ResourceSessionError('resource_ip_changed')
        self._remaining()

    async def _open_impl(self):
        if self._closed:
            raise ResourceSessionError('resource_session_closed')
        if self._opened:
            await self._validate_impl()
            return self
        self._binding = self._route_binding(self.route)
        self._limit(self._binding['expires_at'])
        await self._live()
        if self._context is None:
            self._context = await self._adapter_call('open_context', self.route)
        await self._context_binding()
        self._opened = True
        await self._ip()
        await self._validate_impl(allow_solve=self.solve_challenges)
        return self

    async def _validate_impl(self, allow_solve=False):
        self._ready = False
        await self._live()
        await self._context_binding()
        await self._ip()
        accepted = await self._adapter_call('validate', self._context, self.resource)
        if (isinstance(accepted, dict) and accepted.get('accepted') is False
                and accepted.get('resource') == self.resource
                and accepted.get('reason') == 'challenge' and allow_solve):
            if _epoch(accepted.get('expires_at')) <= self.wall_clock():
                raise ResourceSessionError('resource_challenge_expired')
            html = accepted.get('challenge_html')
            await self._solve_target(html if isinstance(html, str) and len(html) <= 1048576 else None)
            await self._ip()
            accepted = await self._adapter_call('validate', self._context, self.resource)
        if (not isinstance(accepted, dict) or accepted.get('accepted') is not True
                or accepted.get('resource') != self.resource):
            # After a solve the service delivered, it is the solution the site did not take.
            self.reason = ('resource_solution_rejected' if (self.solve or {}).get('outcome') == 'done'
                           else 'resource_target_rejected')
            page = accepted if isinstance(accepted, dict) else {}
            raise ResourceSessionError(self.reason, rejection={'reason': page.get('reason'),
                                                               'status': page.get('status')})
        self._limit(accepted.get('expires_at'))
        await self._context_binding()
        await self._ip()
        await self._live()
        self.checked_at, self.reason, self._ready = self.wall_clock(), None, True
        return self.status

    async def _prepare_managed(self):
        # One paid task per session: a failed or unknown one is never sent again (invariant 2).
        if self._solve_started:
            raise ResourceSessionError('resource_solve_already_attempted')
        if self._managed is None:
            from request_gateway.human_emulator.session import ManagedSession
            from request_gateway.session_manager.solving import WORKFLOW
            options = await self._adapter_call('managed_options', self._context)
            remaining = min(self._deadline-self.clock(), self._expires_at-self.wall_clock())
            self._managed = ManagedSession(target=self.adapter.target_url, workflow=WORKFLOW, grants=self.grants,
                                          route=self.route,
                                          domains=(urlsplit(self.adapter.target_url).hostname,),
                                          max_remaining_seconds=remaining,
                                          clock=self.clock, wall_clock=self.wall_clock, **options)
        await self._call(self._managed.open)
        self._managed.deadline = min(self._managed.deadline, self._deadline)

    async def _solve_target(self, challenge_html=None):
        started = self.clock()
        report = self.solve = {'service': getattr(self.adapter, 'solver_service', None), 'kind': None,
                               'seconds': None, 'outcome': 'failed', 'error': None}
        with _TRACER.start_as_current_span('challenge solve', attributes={'gateway.site': self.resource}) as span:
            try:
                await self._prepare_managed()
                # Optional input of solvers that accept the challenge page (CapSolver html).
                solver = getattr(self._managed, 'solver', None)
                report['service'] = getattr(solver, 'service', None) or report['service']
                report['kind'] = getattr(solver, 'challenge_type', None)
                if solver is not None and hasattr(solver, 'challenge_html'):
                    solver.challenge_html = challenge_html
                self._solve_started = True
                await self._managed.solve_async(self.adapter.target_url)
                self._limit(self.wall_clock()+max(0, self._managed.deadline-self._managed.clock()))
                report['outcome'] = 'done'
            except BaseException as error:
                report['error'] = error_code(error)
                span.set_attribute('error.type', report['error'])
                refusal = reported_provider_error(error)
                if refusal:
                    report['provider_error'] = refusal
                    span.set_attribute('gateway.captcha.provider_error', refusal)
                raise
            finally:
                report['seconds'] = max(0.0, self.clock() - started)
                span.set_attributes({'gateway.solver': report['service'] or 'unknown',
                                     'gateway.captcha.kind': report['kind'] or 'unknown',
                                     'gateway.outcome': report['outcome']})

    async def _close_impl(self):
        if self._closed:
            return
        self._ready, self._closed = False, True
        try:
            if self._managed is not None:
                await self._call(self._managed.close)
        finally:
            if self._owns_context and self._context is not None:
                await self._adapter_call('close_context', self._context)

    async def open_async(self):
        return await self._operate(self._open_impl)

    async def close_async(self):
        return await self._operate(self._close_impl)
