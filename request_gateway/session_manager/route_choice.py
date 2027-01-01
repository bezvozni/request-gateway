"""Which route a new session of a site gets (D-154).

Routes are nobody's: the route provider gives the next one to whoever asks. The
session manager keeps one IP per site: a new session of a site never gets a route or
an exit IP that another live session of the site has, or one being opened. A route a
failure is due to is kept out of the site's new sessions for ``burn_seconds``; the
gateway's pacing rests a route the same way. Nothing free: ``SessionUnavailable``
at once, with the provider's own reason.
"""
import asyncio
import re
import time
import urllib.error

from request_gateway.session_manager.errors import SessionUnavailable, error_code
from request_gateway.shared import http_json

# Failures that say nothing about the route: the session's time ran out, the
# external entry or the solver's grant failed, the solver service itself failed,
# or the gateway could not finish its own check through the provider's proxy
# (for example while the provider restarts). The route is not kept out for the
# full burn period for these.
_NOT_ROUTE_FAULT = ('_too_short', 'session_expired', 'route_expired', 'external', 'grant',
                    'solver_', 'captchaai_', 'capsolver_', 'capzy_', 'impulse_',
                    'resource_adapter_observe_ip_failed', 'resource_adapter_validate_failed')
# Of those, the gateway's own checks that it could not finish: the route is set
# aside briefly instead of burned (D-160), because it says nothing about the exit
# IP being rejected.
_CHECK_FAILED = frozenset(('resource_adapter_observe_ip_failed', 'resource_adapter_validate_failed'))
# A CAPTCHA service's own word that the exit IP is banned or blacklisted for the
# site: that is the route's fault, so the route is kept out.
_ROUTE_ERRORS = frozenset(('ERROR_PROXY_BANNED', 'ip_blacklisted'))


def route_fault(error):
    """Whether a failure is the route's fault, so the route is kept out of the site."""
    if getattr(error, 'provider_error', None) in _ROUTE_ERRORS:
        return True
    code = error_code(error)
    return not any(part in code for part in _NOT_ROUTE_FAULT)


def check_failed(error):
    """Whether the gateway's own check of a route could not finish (D-160)."""
    return error_code(error) in _CHECK_FAILED


def where(handle):
    """The route id and exit IP of a session, as far as they are known."""
    route = handle.route or {}
    return route.get('id'), route.get('exit_ip')


def _refusal(error):
    """The route provider's own reason for giving no route, such as
    ``no_healthy_provider``; otherwise the error's code."""
    if isinstance(error, urllib.error.HTTPError):
        code = http_json.error_code(error)
        if isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code):
            return code
    return error_code(error)


class RouteChoice:
    """The routes each site may not get now, and the next one it may.

    ``sessions`` are the live sessions (objects with ``site`` and ``handle``); a route
    being opened is registered under a token until ``done``."""

    def __init__(self, hub, *, burn_seconds=1800, check_retry_seconds=60, wall_clock=time.time):
        self.hub, self.burn_seconds, self.wall_clock = hub, burn_seconds, wall_clock
        self.check_retry_seconds = check_retry_seconds
        self.burned = {}      # (site, route id) -> until
        self.opening = {}     # token -> (site, route id, exit IP) of a session being opened
        self.site_locks = {}  # site -> lock around choosing a route for it

    def burn(self, site, route_id):
        if route_id:
            self.burned[(site.name, route_id)] = self.wall_clock() + self.burn_seconds

    def set_aside(self, site, route_id):
        """Keep a route out briefly after a check the gateway could not finish (D-160):
        not the full burn period, and never shorter than what is already set."""
        if route_id:
            key = (site.name, route_id)
            self.burned[key] = max(self.burned.get(key, 0), self.wall_clock() + self.check_retry_seconds)

    def rest(self, site, route_id, until):
        """Keep a route out of the site's new sessions until ``until`` (the gateway's pacing)."""
        if route_id:
            key = (site.name, route_id)
            self.burned[key] = max(self.burned.get(key, 0), until)

    def excluded(self, site):
        now = self.wall_clock()
        for key in [key for key, until in self.burned.items() if until <= now]:
            del self.burned[key]
        return tuple(sorted(route for name, route in self.burned if name == site.name))

    def held(self, site, sessions):
        """Route ids and exit IPs of the site's live sessions and those being opened (D-154).

        One IP per site: the route provider gives routes to anyone, so this service keeps
        its own sessions of a site apart."""
        held = set()
        for session in sessions:
            if session.site.name == site.name:
                held.update(value for value in where(session.handle) if value)
        for name, route_id, address in self.opening.values():
            if name == site.name:
                held.update(value for value in (route_id, address) if value)
        return held

    def _lock(self, site):
        return self.site_locks.setdefault(site.name, asyncio.Lock())

    async def next(self, site, domains, token, sessions):
        """The next route for a new session of ``site``: not one the site refused, not
        one its other sessions have. Nothing free: ``SessionUnavailable`` at once."""
        async with self._lock(site):
            exclude = set(self.excluded(site)) | self.held(site, sessions)
            try:
                route = await asyncio.to_thread(self.hub.next, exclude=sorted(exclude), domains=domains)
            except Exception as error:
                # Nothing given: the route provider has tried every source it has.
                raise SessionUnavailable(_refusal(error)) from None
            if not isinstance(route, dict) or not route.get('id') or {route.get('id'), route.get('exit_ip')} & exclude:
                raise SessionUnavailable('route_invalid')
            self.opening[token] = (site.name, route['id'], route.get('exit_ip'))
            return route

    async def take(self, site, route, token, sessions):
        """Open the site on exactly ``route``, by the same rules as any session's route:
        ``route_taken`` when the site refused it lately or another of its sessions has the
        route or its exit IP (D-154)."""
        async with self._lock(site):
            if {route.get('id'), route.get('exit_ip')} & (set(self.excluded(site)) | self.held(site, sessions)):
                raise SessionUnavailable('route_taken', retryable=False)
            self.opening[token] = (site.name, route['id'], route.get('exit_ip'))

    def done(self, token):
        """The session opened under ``token`` is open or failed: its route is no longer being opened."""
        self.opening.pop(token, None)
