"""One route shared by the target client and the remote CAPTCHA solver.

The client uses the route's local proxy; the solver's browser reaches the same route
through the pinggy service's entry with a grant for that one solve. Challenge detection
and target acceptance remain the caller's responsibility. No request or paid
submission is replayed here.

The caller also gives what the human emulator does not know itself: the sites'
``Workflow`` and the grants, any object with ``grant(route_id, domains, seconds)`` and
``revoke(grant_id)`` (the pinggy service's client, which the gateway makes).
"""
from contextlib import closing
import asyncio
import inspect
import ipaddress
import math
import re
import threading
import time
import urllib.error
from urllib.parse import urlsplit

from request_gateway.human_emulator.errors import SolverError
from request_gateway.human_emulator.tasks.base import normalize_solution
from request_gateway.shared.aio import complete
from request_gateway.shared.http_json import error_code


# What the pinggy service may answer a grant with; anything else is a failed grant.
_GRANT_REFUSALS = ('external_bridge_unavailable', 'unknown_route', 'routes_unavailable')


def _refusal(error):
    code = error_code(error)
    return code if code in _GRANT_REFUSALS else 'managed_grant_failed'


class ManagedSession:
    """One paid solve on a route the caller already holds.

    The caller gives the route and either its HTTP client on that route or the
    browser's ``observe_ip``/``apply_solution`` callbacks. ``solve_async`` means
    solver-ready only; callers must independently verify the target response.
    ``workflow`` makes the solver when none is given, and names the grant's domains
    and the cookies' scope; ``grants`` lets the solver's browser into the route.
    """

    def __init__(self, solver=None, *, route, workflow, grants, target=None, challenge_type='auto',
                 http=None, domains=None,
                 observe_ip=None, apply_solution=None,
                 ttl_seconds=900, max_remaining_seconds=None,
                 clock=time.monotonic, wall_clock=time.time):
        if max_remaining_seconds is not None and (type(max_remaining_seconds) not in (int, float)
                or not math.isfinite(max_remaining_seconds) or max_remaining_seconds < 0):
            raise ValueError('managed_max_remaining_seconds_invalid')
        budget_deadline = None if max_remaining_seconds is None else clock() + max_remaining_seconds
        if (observe_ip is None) != (apply_solution is None) or http is not None and observe_ip is not None:
            raise ValueError('managed_adapter_requires_observe_and_apply_without_http')
        if http is None and observe_ip is None:
            raise ValueError('managed_http_or_adapter_required')
        if grants is None:
            raise ValueError('managed_grants_required')
        self.workflow = workflow
        if solver is None:
            solver = workflow.create_solver(target, challenge_type=challenge_type, allowed_domains=domains)
        self.solver = solver
        self._observe_callback, self._apply_callback = observe_ip, apply_solution
        self.grants = grants
        self.route = route
        self.http = http
        self.domains = tuple(domains or solver.domains)
        if not self.domains or not set(self.domains).issubset(solver.domains):
            raise ValueError('managed_target_domains_invalid')
        self.ttl_seconds = ttl_seconds
        self.clock, self.wall_clock = clock, wall_clock
        self._budget_deadline = budget_deadline
        self.grant = None
        self.deadline = 0
        self.attempted = False
        self.ready = False
        self.applied = False
        self._solve_lock = threading.Lock()
        self.closed = False
        self.opened = False

    def __repr__(self):
        return f'<ManagedSession opened={self.opened} ready={self.ready} closed={self.closed}>'

    def open(self):
        if self.closed:
            raise SolverError('managed_session_closed')
        if self.opened:
            try:
                self._remaining()
            except BaseException:
                self.close()
                raise
            return self
        try:
            route = self.route
            if (not isinstance(route, dict) or not isinstance(route.get('id'), str)
                    or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', route['id'])):
                raise SolverError('managed_route_invalid')
            local = urlsplit(route.get('proxy_url', ''))
            if local.scheme != 'http' or not local.hostname or not local.port or local.username != route['id']:
                raise SolverError('managed_route_invalid')
            end = route.get('ends_at')
            # A route has no end unless its source gives one: the solve is bounded
            # by its budget, else by this session's own window.
            remaining = self.ttl_seconds if end is None else float(end) - self.wall_clock()
            if not math.isfinite(remaining) or remaining <= 0:
                raise SolverError('managed_session_expired')
            self.deadline = self.clock() + remaining
            if self._budget_deadline is not None:
                self.deadline = min(self.deadline, self._budget_deadline)
                self._remaining()
            self.address = str(ipaddress.ip_address(route['exit_ip']))
            if self._observe_callback is None and (getattr(self.http, 'trust_env', True)
                    or any(self.http.proxies.get(scheme) != route['proxy_url']
                           for scheme in ('http', 'https'))):
                raise SolverError('managed_http_binding_invalid')
            self.opened = True
            return self
        except (KeyError, TypeError, ValueError):
            self.close()
            raise SolverError('managed_route_invalid') from None
        except BaseException:
            self.close()
            raise

    def _remaining(self):
        if self.closed or self.clock() >= self.deadline:
            raise SolverError('managed_session_expired')
        return self.deadline - self.clock()

    def verify_ip(self):
        """The exit IP through the caller's HTTP client must still be the route's."""
        remaining = self._remaining()
        with closing(self.http.get('https://api.ipify.org/', timeout=min(20, remaining),
                                   allow_redirects=False)) as response:
            if response.status_code != 200:
                raise SolverError('managed_ip_check_failed')
            try:
                actual = str(ipaddress.ip_address(response.text.strip()))
            except ValueError:
                raise SolverError('managed_ip_check_failed') from None
        return self._check_ip(actual)

    def _check_ip(self, value):
        try:
            actual = str(ipaddress.ip_address(value))
        except (TypeError, ValueError):
            raise SolverError('managed_ip_check_failed') from None
        if actual != self.address:
            raise SolverError('managed_ip_changed')
        self._remaining()
        return actual

    def _preflight(self, url):
        if self.attempted:
            raise SolverError('managed_solve_already_attempted')
        self.open()
        target = urlsplit(url)
        if (target.scheme != 'https' or target.hostname not in self.domains
                or target.username or target.password or target.port not in (None, 443)):
            raise SolverError('managed_target_invalid')
        if self._remaining() < self.solver.timeout + 80:
            raise SolverError('managed_session_too_short')

    def _grant(self):
        """The solver's way into this route through the pinggy entry, for this solve.

        It carries the session's domains and ends with the session's time left."""
        seconds = int(min(1800, max(30, self._remaining())))
        domains = self.workflow.session_domains(self.domains, solver=self.solver)
        try:
            grant = self.grants.grant(self.route['id'], domains, seconds)
        except urllib.error.HTTPError as error:
            raise SolverError(_refusal(error)) from None
        self.grant = grant
        try:
            external = urlsplit(grant['external_proxy_url'])
            if (grant['route'] != self.route['id'] or grant['exit_ip'] != self.address
                    or external.scheme != 'http' or not external.hostname or not external.port
                    or external.username != grant['grant_id'] or not external.password):
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise SolverError('managed_grant_invalid') from None
        return grant['external_proxy_url']

    def _revoke(self):
        grant, self.grant = self.grant, None
        if isinstance(grant, dict) and isinstance(grant.get('grant_id'), str):
            try:
                self.grants.revoke(grant['grant_id'])
            except Exception:
                pass  # It ends at its own time anyway.

    def _submit(self, url):
        if self.attempted:
            raise SolverError('managed_solve_already_attempted')
        if (self._budget_deadline is not None
                and self._remaining() < self.solver.timeout + 80):
            raise SolverError('managed_session_too_short')
        proxy = self._grant()
        self.attempted = True
        try:
            return self.solver.solve(url, proxy)
        finally:
            self._revoke()

    def _result(self, result):
        result = normalize_solution(result)
        self.deadline = min(self.deadline, self.clock() + result['expires_in'] - 10)
        self._remaining()
        self.ready = True
        return result

    def _apply_http(self, url, result):
        self.http.headers['User-Agent'] = result['user_agent']
        domain, path = self.workflow.cookie_scope(url)
        for name, value in result['cookies'].items():
            self.http.cookies.set(name, value, domain=domain, path=path)

    async def _callback(self, callback, *args):
        if inspect.iscoroutinefunction(callback):
            return await complete(callback(*args))
        result = await complete(asyncio.to_thread(callback, *args))
        return await complete(result) if inspect.isawaitable(result) else result

    async def _verify_ip_async(self):
        if self._observe_callback is None:
            return await complete(asyncio.to_thread(self.verify_ip))
        self._remaining()
        try:
            value = await self._callback(self._observe_callback)
        except Exception:
            raise SolverError('managed_ip_check_failed') from None
        return self._check_ip(value)

    async def solve_async(self, url):
        """Check the IP, solve once through a grant, check the IP again and apply the result."""
        if not self._solve_lock.acquire(blocking=False):
            raise SolverError('managed_solve_in_progress')
        try:
            await complete(asyncio.to_thread(self._preflight, url))
            await self._verify_ip_async()
            result = self._result(await complete(asyncio.to_thread(self._submit, url)))
            await self._verify_ip_async()
            if self._apply_callback is not None:
                try:
                    applied = await self._callback(self._apply_callback, url, result)
                except Exception:
                    raise SolverError('managed_solution_application_failed') from None
                if not isinstance(applied, dict) or applied.get('applied') is not True:
                    raise SolverError('managed_solution_application_failed')
            else:
                await complete(asyncio.to_thread(self._apply_http, url, result))
            self._remaining()
            self.applied = True
            return result
        except BaseException:
            await complete(asyncio.to_thread(self.close))
            raise
        finally:
            self._solve_lock.release()

    def close(self):
        """End the grant. The HTTP client and the route stay the caller's."""
        if self.closed:
            return
        self.closed = True
        self._revoke()
