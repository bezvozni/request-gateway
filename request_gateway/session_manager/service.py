"""Session service: issue checked sessions, classify client responses, solve or replace.

A session is one route (one exit IP for its whole life) plus the cookies and
User-Agent that opened the site on it. The provider opens the site's check page
before issuing, solving a CAPTCHA if one comes. Clients report the responses
they get; the provider classifies them with its own rules and answers:

- ``continue``: a normal page, or a CAPTCHA the provider has just solved on the
  reported URL (fresh cookies and User-Agent come with the answer);
- ``replaced``: the old session is closed and a new one, on another route, is
  returned. Routes that failed a site are kept out of its new sessions for
  ``burn_seconds``.

Its parts:
- ``route_choice``: which route a new session of a site gets: one IP per site (D-154),
  and routes kept out of a site;
- ``solver_rotation``: which CAPTCHA service a new session of a site gets, and when a
  failing one is set aside;
- ``route_watch``: the provider's route list as this service follows it: sessions whose
  route is gone or moved, and new routes due for their first check (D-142).

A new route is checked on every site before anyone gets it for that site:
``open_on`` opens the site on exactly that route. The check is the warm-up every
session does: the site's check page, a paid CAPTCHA solve only if one comes, and a
route the failure is due to is kept out of the site. A route a client gets for a site
before its first check there is checked by its own warm-up, so no route reaches a
client of a site unchecked for it.

The rules are in ``decide``. Sessions live in memory: after a restart of
the service clients get ``unknown_session`` and ask for a new one. A session has
no TTL.

Only a session's holder can say it is alive. A client's session lives while
its holder renews it (``heartbeat``; a ``check`` counts too): ``reap`` closes it
``SESSION_HEARTBEAT_SECONDS`` after the last renewal and its route is free for the
site again. The window is the service's, the same for every client. A session with
a ``check`` in progress is never closed for a missed beat: its holder is waiting for
us. The gateway's own pool sessions have no window: their holder is this process.

What it does goes to the shared telemetry (``telemetry.py``, D-156): each opening is the
span ``session open``, and sessions created, replaced, ended (with why) or failed to
open, the challenges it saw and the solves are counted.
"""
import asyncio
from dataclasses import replace
import secrets
import time

from opentelemetry import trace

from request_gateway.checkers.throughput import Throughput
from problem_solvers import CONTINUE, SOLVE, decide
from request_gateway.session_manager.errors import SessionUnavailable
from problem_solvers import error_code
from request_gateway.session_manager.route_choice import RouteChoice, check_failed, where
from problem_solvers import route_fault
from request_gateway.session_manager.route_watch import ROUTES_SECONDS, SEEN_SECONDS, RouteWatch
from request_gateway.session_manager.sites import SITES
from problem_solvers import classify, within
from problem_solvers import SOLUTION_REJECTED, SolverRotation, solver_order
from problem_solvers import SessionTelemetry
from problem_solvers.shared import jsonlog

# Callers and tests import these from here; they live in the parts above.
__all__ = ('SessionService', 'SessionUnavailable', 'SESSION_HEARTBEAT_SECONDS', 'ROUTES_SECONDS',
           'SEEN_SECONDS', 'solver_order')

# A client's session ends this long after its holder's last renewal.
SESSION_HEARTBEAT_SECONDS = 15
_TRACER = trace.get_tracer(__name__)


class _Session:
    def __init__(self, session_id, site, handle, domains, ttl_seconds, issued_at,
                 service='auto', heartbeat_seconds=None):
        self.id, self.site, self.handle = session_id, site, handle
        self.domains, self.ttl_seconds, self.issued_at = domains, ttl_seconds, issued_at
        # The holder's window. None: the gateway's own pool session, which has no window.
        self.heartbeat_seconds, self.beat = heartbeat_seconds, issued_at
        self.service = service
        self.clean_since_vouch, self.resolves, self.solved_at_issue = 0, 0, handle.solved
        # When its last CAPTCHA was solved; None: none was.
        self.solved_at = issued_at if handle.solved else None
        self.lock = asyncio.Lock()

    @property
    def route_id(self):
        return self.handle.route.get('id')

    def view(self, *, private):
        """``private`` adds what only the owning client may see: proxy URL and cookies."""
        route = self.handle.route
        value = {'session_id': self.id, 'site': self.site.name, 'route': self.route_id,
                 'exit_ip': route.get('exit_ip'),
                 # A session has no end unless its route has one (a Tor circuit).
                 'expires_at': route.get('ends_at'), 'issued_at': self.issued_at,
                 'solved_at_issue': self.solved_at_issue, 'resolves': self.resolves,
                 'clean_since_vouch': self.clean_since_vouch,
                 'solver': None if self.service == 'auto' else self.service}
        if self.heartbeat_seconds is not None:
            value['heartbeat_seconds'] = self.heartbeat_seconds
        if private:
            # The client is on the host: it gets the route's address there, not the
            # one the gateway uses inside the Compose network.
            value.update(proxy_url=route.get('host_proxy_url') or route.get('proxy_url'), **self.handle.snapshot())
        return value


class SessionService:
    def __init__(self, hub=None, *, grants=None, make_handle=None, sites=None, ttl_seconds=900,
                 burn_seconds=1800, check_retry_seconds=60, max_resolves=1, issue_attempts=3,
                 wall_clock=time.time, solver_order=None, solver_failures_to_switch=2,
                 solver_cooldown_seconds=1800, telemetry=None):
        # The solver's way into a route: the pinggy service's client, which the
        # gateway gives. Without it a session's CAPTCHA cannot be solved.
        self.grants = grants
        if hub is None:
            # The route provider: one API for every source, VPN or Tor. Which
            # source fits a site's domains is its choice, not this service's.
            from route_provider_client import VPNHubClient
            hub = VPNHubClient()
        if make_handle is None:
            from request_gateway.session_manager.handle import make_handle
        self.hub, self.make_handle = hub, make_handle
        self.sites = SITES if sites is None else sites
        self.ttl_seconds = ttl_seconds
        self.max_resolves, self.issue_attempts = max_resolves, issue_attempts
        self.wall_clock = wall_clock
        self.sessions = {}
        self.routes = RouteChoice(hub, burn_seconds=burn_seconds, check_retry_seconds=check_retry_seconds,
                                  wall_clock=wall_clock)
        self.rotation = SolverRotation(solver_order, failures_to_switch=solver_failures_to_switch,
                                       cooldown_seconds=solver_cooldown_seconds, wall_clock=wall_clock)
        self.watch = RouteWatch(hub, wall_clock=wall_clock)
        self.throughput = Throughput(wall_clock)   # what real traffic did per site and route
        self.telemetry = telemetry or SessionTelemetry()

    @property
    def burned(self):
        """Routes kept out of a site's new sessions: (site, route id) -> until."""
        return self.routes.burned

    def rest_route(self, site, route_id, until):
        """Keep a route out of the site's new sessions until ``until`` (the gateway's pacing)."""
        self.routes.rest(site, route_id, until)

    def solvers(self):
        """Per solvable site: service order, the current one, what is set aside and why."""
        return self.rotation.report(self.sites.values())

    # --- issue ---------------------------------------------------------------------
    async def create(self, site_name, *, domains=(), renewed=False):
        """``renewed``: a client holds it and renews it; the pool's own sessions are not.

        A session has no TTL: it lives while its holder renews it and its route is
        listed. ``self.ttl_seconds`` bounds one opening or re-solve on its route."""
        site = self.sites.get(site_name)
        if site is None:
            raise ValueError('unknown_site')
        extra = tuple(str(domain).strip().lower().rstrip('.') for domain in domains or ())
        if any(not domain or not within('https://' + domain + '/', (domain,)) for domain in extra):
            raise ValueError('invalid_domains')
        session_domains = tuple(dict.fromkeys((*site.domains, *extra)))
        last = 'session_unavailable'
        for _ in range(self.issue_attempts):
            token = object()
            try:
                route = await self.routes.next(site, session_domains, token, self.sessions.values())
                try:
                    session = await self._open(site, route, session_domains, renewed=renewed)
                except Exception as error:
                    last = error_code(error)
                    continue
                return session.view(private=True)
            finally:
                self.routes.done(token)
        raise SessionUnavailable(last)

    async def open_on(self, site_name, route):
        """A gateway session of the site on exactly ``route``: a new route's first check.

        The same rules as any session's route: ``route_taken`` when the site refused the
        route lately or another of its sessions has the route or its exit IP (D-154)."""
        site = self.sites[site_name]
        token = object()
        await self.routes.take(site, route, token, self.sessions.values())
        try:
            session = await self._open(site, route, site.domains, renewed=False)
        finally:
            self.routes.done(token)
        return session.view(private=True)

    async def _open(self, site, route, domains, *, renewed):
        """Open the site on ``route``: its check page, with a CAPTCHA solve if one comes.

        A failure the route is to blame for keeps the route out of the site's new
        sessions for ``burn_seconds``; the failure is raised."""
        service = self.rotation.choose(site)
        attributes = {'gateway.site': site.name, 'gateway.route.provider': route.get('service') or 'unknown',
                      'gateway.solver': service or 'paused'}
        # No service may be paid now: the page opens only if no challenge comes.
        opened = site if service else replace(site, solvable=False)
        with _TRACER.start_as_current_span('session open', attributes=attributes) as span:
            handle = self.make_handle(opened, site.check_url, hub=self.hub, grants=self.grants, domains=domains,
                                      ttl_seconds=self.ttl_seconds, route=route, service=service or 'auto')
            try:
                await handle.open()
            except Exception as error:
                code = error_code(error)
                span.set_attributes({'gateway.outcome': 'failed', 'error.type': code})
                self._note_rejection(site, service, route, code, error, span)
                self._count_solve(site, handle)
                self.telemetry.changed(site.name, 'failed', code)
                self.rotation.outcome(site, service, error)
                self.throughput.open_failed(site.name, route['id'], route.get('exit_ip'))
                # A check the gateway could not finish is the provider's restart, not the
                # route or the solver: set the route aside whether or not a solve can be paid.
                if check_failed(error):
                    self.routes.set_aside(site, route['id'])
                # Without a solve every challenged route fails: that is not the route's fault.
                elif service and route_fault(error):
                    self.routes.burn(site, route['id'])
                raise
            span.set_attribute('gateway.outcome', 'done')
        self._count_solve(site, handle)
        self.rotation.outcome(site, service, solved=handle.solved)
        self.throughput.opened(site.name, *where(handle), handle.solved)
        session = _Session(secrets.token_hex(16), site, handle, domains, self.ttl_seconds,
                           self.wall_clock(), service=service,
                           heartbeat_seconds=SESSION_HEARTBEAT_SECONDS if renewed else None)
        self.sessions[session.id] = session
        self.telemetry.changed(site.name, 'created', 'client' if renewed else 'pool')
        return session

    def _note_rejection(self, site, service, route, code, error, span):
        """Say why a page was not accepted: the check's reason and the HTTP status, never the page."""
        rejection = getattr(error, 'rejection', None)
        if not rejection:
            return
        reason, status = rejection.get('reason') or 'unknown', rejection.get('status')
        span.set_attribute('gateway.rejection.reason', reason)
        if type(status) is int:
            span.set_attribute('gateway.rejection.status', status)
        if code == SOLUTION_REJECTED:
            jsonlog.event('sessions', 'solution_rejected', site=site.name, solver=service, reason=reason,
                          status=status, provider=route.get('service') or 'unknown')

    def _count_solve(self, site, handle):
        """Count the solve ``handle`` made, if it made one."""
        report = getattr(handle, 'solve_report', None)
        if report:
            self.telemetry.solved(site.name, report)

    def first_checks_due(self):
        """``(site, route)`` for each route listed for the first time, once per site it serves."""
        return self.watch.first_checks_due(self.sites.values())

    # --- client reports ------------------------------------------------------------
    async def check(self, session_id, *, url, status, headers=None, body=''):
        session = self.sessions.get(session_id)
        if session is None:
            raise KeyError('unknown_session')
        if not within(url, session.domains):
            raise ValueError('url_outside_session')
        if type(status) is not int or not 100 <= status <= 599:
            raise ValueError('invalid_status')
        session.beat = self.wall_clock()   # the holder reports: it is alive
        async with session.lock:
            if self.sessions.get(session_id) is not session:
                raise KeyError('unknown_session')
            try:
                return await self._check(session, url, status, headers, body)
            finally:
                # A solve may take minutes: the holder's window starts again when it ends.
                session.beat = self.wall_clock()

    async def _check(self, session, url, status, headers, body):
        state = classify(url, status, headers, body)
        solvable = (session.site.solvable and session.service is not None
                    and not self.rotation.paused(session.site, session.service))
        action, reason = decide(state, solvable=solvable,
                                       clean_since_vouch=session.clean_since_vouch,
                                       resolves=session.resolves, max_resolves=self.max_resolves)
        if state is not None:
            self.throughput.verdict(session.site.name, *where(session.handle), state, reason)
            self.telemetry.challenged(session.site.name, state, action)
        if action == CONTINUE:
            session.clean_since_vouch += 1
            return {'action': 'continue', 'reason': reason}
        if action == SOLVE:
            session.resolves += 1
            solved, failure = await self._resolve(session, url)
            self.throughput.solve(session.site.name, *where(session.handle), solved is not None)
            if solved is not None:
                session.clean_since_vouch, session.solved_at = 0, self.wall_clock()
                return {'action': 'continue', 'reason': 'solved', **solved}
            # A session that ran out of time or a solver that failed says nothing about the route,
            # unless the service says the exit IP is banned. A check the gateway could not finish
            # sets the route aside briefly, not for the burn period.
            if check_failed(failure):
                self.routes.set_aside(session.site, session.route_id)
                return await self._replace(session, 'resolve_failed', burn=False)
            return await self._replace(session, 'resolve_failed', burn=route_fault(failure))
        return await self._replace(session, reason)

    async def _resolve(self, session, url):
        """Solve on the client's URL with the session's own route and context.

        Returns (the session's cookies and User-Agent, None) or (None, the error).
        """
        handle = self.make_handle(session.site, url, hub=self.hub, grants=self.grants, domains=session.domains,
                                  ttl_seconds=session.ttl_seconds, route=session.handle.route,
                                  context=session.handle.context, service=session.service)
        try:
            await handle.open()
        except Exception as error:
            self._count_solve(session.site, handle)
            self.rotation.outcome(session.site, session.service, error)
            return None, error
        else:
            self._count_solve(session.site, handle)
            self.rotation.outcome(session.site, session.service, solved=handle.solved)
            return session.handle.snapshot(), None
        finally:
            try:
                await handle.close()
            except Exception:
                pass

    async def _replace(self, session, reason, *, burn=True):
        if burn:
            self.routes.burn(session.site, session.route_id)
        self.telemetry.changed(session.site.name, 'replaced', reason)
        await self.close(session.id, reason='replaced')
        try:
            new = await self.create(session.site.name,
                                    domains=tuple(d for d in session.domains if d not in session.site.domains),
                                    renewed=session.heartbeat_seconds is not None)
        except SessionUnavailable as error:
            return {'action': 'closed', 'reason': reason, 'error': error.code, 'retryable': error.retryable}
        return {'action': 'replaced', 'reason': reason, 'session': new}

    # --- end -----------------------------------------------------------------------
    async def close(self, session_id, *, reason='closed'):
        """End a session; ``reason`` says why: ``closed`` by its holder, ``idle``, ..."""
        session = self.sessions.pop(session_id, None)
        if session is None:
            return False
        self.telemetry.changed(session.site.name, 'ended', reason)
        try:
            await session.handle.close()
        except Exception:
            pass
        return True

    def heartbeat(self, session_ids):
        """Renew the sessions a holder still uses and name those that ended."""
        now, alive, ended = self.wall_clock(), [], []
        for session_id in session_ids:
            session = self.sessions.get(session_id)
            if session is None:
                ended.append(session_id)
            else:
                session.beat = now
                alive.append(session_id)
        return {'alive': alive, 'ended': ended}

    async def reap(self):
        """Close sessions whose route is gone or shows another exit IP, those past
        their route's end (a Tor circuit has one) and those whose holder stopped
        renewing them."""
        now = self.wall_clock()
        moved = await self.watch.moved(self.sessions, now)
        ended = {}
        for session_id, session in self.sessions.items():
            if session_id in moved:
                ended[session_id] = 'route_changed'
            elif self._route_over(session, now):
                ended[session_id] = 'route_ended'
            elif self._holder_silent(session, now):
                ended[session_id] = 'holder_silent'
        for session_id, reason in ended.items():
            await self.close(session_id, reason=reason)
        return len(ended)

    @staticmethod
    def _route_over(session, now):
        ends = session.handle.route.get('ends_at')
        return ends is not None and ends <= now

    @staticmethod
    def _holder_silent(session, now):
        return (session.heartbeat_seconds is not None and not session.lock.locked()
                and session.beat + session.heartbeat_seconds <= now)

    async def close_all(self):
        self.watch.close()
        for session_id in list(self.sessions):
            await self.close(session_id, reason='shutdown')

    def list(self):
        return [session.view(private=False) for session in self.sessions.values()]
