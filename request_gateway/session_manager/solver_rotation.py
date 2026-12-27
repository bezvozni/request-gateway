"""Which CAPTCHA service a new session of a site gets.

CAPTCHA is the session manager's business only: clients never pick a solver. A site's
services are tried in catalog order (the configured default first; only services with
a key, unless none has one). After ``failures_to_switch`` service-side failures in a
row on a site, the service is set aside for that site for ``cooldown_seconds`` and new
sessions take the next one. A session keeps its service for its whole life: a re-solve
uses the service its session was prepared for, and a failed or unknown paid task is
never sent again on the same session.

A service that refuses our account (no balance, a bad key) is set aside at its first
such answer. Until a later attempt gets through, every service that may still solve
goes before it, also when all of them are set aside.

A service whose solutions the site rejects takes money for nothing. After
``rejections_to_pause`` solutions in a row that the site did not take, the service is
paused for that site for ``cooldown_seconds``: no solve is paid for, also when the site
has no other service. Then one more rejected solution pauses it again, and an accepted
one ends the count.
"""
import time
from urllib.parse import urlsplit

from request_gateway.session_manager.errors import error_code
from request_gateway.shared import jsonlog

# The session's code when the service delivered a solution and the site did not take it.
SOLUTION_REJECTED = 'resource_solution_rejected'

# Failures of the CAPTCHA service itself: it rejected or lost the task, answered
# something unknown or had no free slot. A key missing from the environment does not
# reach here as a solver error, so it is not counted. Vendor answers about the proxy
# (banned or unreachable, a blacklisted IP) speak about the route, and the time
# budget is the session's own limit: neither counts against the service.
_SERVICE_FAULT = ('captchaai_', 'capsolver_', 'capzy_', 'impulse_', 'solver_')
# Vendor answers about our account: every task gets the same one until the owner tops
# up the balance or changes the key.
_ACCOUNT_ERRORS = frozenset((
    'ERROR_ZERO_BALANCE', 'ERROR_NO_BALANCE', 'ERROR_KEY_DENIED_ACCESS',
    'ERROR_KEY_DOES_NOT_EXIST', 'ERROR_WRONG_USER_KEY'))
_NOT_SERVICE_FAULT = ('solver_submission_window_too_short',)


def _service_fault(error):
    from request_gateway.human_emulator.errors import SolverError
    if not isinstance(error, SolverError):
        return False
    code = str(error)
    if code in _NOT_SERVICE_FAULT or not code.startswith(_SERVICE_FAULT):
        return False
    vendor = str(getattr(error, 'provider_error', None) or '').lower()
    return 'proxy' not in vendor and 'blacklist' not in vendor


def _solver_order(site):
    """A solvable site's CAPTCHA services in catalog order; only those with a key, if any has one."""
    if not site.solvable:
        return ()
    from request_gateway.human_emulator import credentials
    from request_gateway.session_manager.solving import resource_for, service_order
    resource = resource_for(urlsplit(site.check_url).hostname)
    order = service_order(resource) if resource else ()
    ready = tuple(service for service in order if credentials.configured(service))
    return ready or order


class SolverRotation:
    """The current service of each site, what is set aside, and why."""

    def __init__(self, order=None, *, failures_to_switch=2, cooldown_seconds=1800, rejections_to_pause=5,
                 wall_clock=time.time):
        self.order = order or _solver_order
        self.failures_to_switch, self.cooldown_seconds = failures_to_switch, cooldown_seconds
        self.rejections_to_pause = rejections_to_pause
        self.wall_clock = wall_clock
        self.rejections = {}  # (site, service) -> solutions in a row the site did not take
        self.pauses = {}      # (site, service) -> until: no solve is paid for
        self.failures = {}  # (site, service) -> service-side failures in a row
        self.aside = {}     # (site, service) -> until
        self.refused = set()  # (site, service) whose last answer refused our account
        self.switches = {}  # site -> the last service set aside, why and when

    def paused(self, site, service):
        """Whether ``site`` keeps rejecting this service's solutions: no solve is paid for now."""
        return self.pauses.get((site.name, service), 0) > self.wall_clock()

    def choose(self, site):
        """The service for a new session of ``site``: the first one not set aside. None: every
        service is paused, so the session opens without a solve or not at all."""
        order = self.order(site)
        if not order:
            return 'auto'
        order = [service for service in order if not self.paused(site, service)]
        if not order:
            return None
        now = self.wall_clock()
        for key in [key for key, until in self.aside.items() if until <= now]:
            del self.aside[key]
        for service in order:
            if (site.name, service) not in self.aside:
                return service
        # All set aside: the one that comes back first beats no session at all. One that
        # refuses our account cannot solve, so it is the last choice.
        return min(order, key=lambda service: ((site.name, service) in self.refused,
                                               self.aside[(site.name, service)]))

    def outcome(self, site, service, error=None, solved=False):
        """Count a session's opening or re-solve: a solve clears the failures in a row,
        a service-side failure adds one, and enough of them set the service aside. A
        refusal of our account sets it aside at once."""
        if service in ('auto', None):
            return
        key = (site.name, service)
        if error is not None and error_code(error) == SOLUTION_REJECTED:
            self._rejected(site, service)
            return
        if error is None:
            if solved:
                self.rejections.pop(key, None)
                self.pauses.pop(key, None)
                self.failures.pop(key, None)
                self.refused.discard(key)
            return
        if not _service_fault(error):
            return
        refused = getattr(error, 'provider_error', None) in _ACCOUNT_ERRORS
        if refused:
            self.refused.add(key)
        else:
            self.refused.discard(key)
        failures = self.failures.get(key, 0) + 1
        if failures < self.failures_to_switch and not refused:
            self.failures[key] = failures
            return
        self.failures.pop(key, None)
        now = self.wall_clock()
        self.aside[key] = now + self.cooldown_seconds
        self.switches[site.name] = {'set_aside': service, 'reason': error_code(error), 'at': now}

    def _rejected(self, site, service):
        key = (site.name, service)
        self.rejections[key] = self.rejections.get(key, 0) + 1
        if self.rejections[key] < self.rejections_to_pause:
            return
        now = self.wall_clock()
        self.pauses[key] = now + self.cooldown_seconds
        self.switches[site.name] = {'set_aside': service, 'reason': SOLUTION_REJECTED, 'at': now}
        jsonlog.event('sessions', 'solves_paused', site=site.name, solver=service,
                      rejected_in_a_row=self.rejections[key], seconds=self.cooldown_seconds)

    def report(self, sites):
        """Per solvable site: service order, the current one, what is set aside and why."""
        report = {}
        for site in sites:
            order = self.order(site)
            if not order:
                continue
            current = self.choose(site)
            now = self.wall_clock()
            report[site.name] = {
                'order': list(order), 'current': current,
                'set_aside': {service: round(until - now) for (name, service), until
                              in self.aside.items() if name == site.name},
                'paused': {service: round(self.pauses[(site.name, service)] - now) for service in order
                           if self.paused(site, service)},
                'failures_in_a_row': {service: count for (name, service), count
                                      in self.failures.items() if name == site.name},
                'last_switch': self.switches.get(site.name)}
        return report
