"""What the session service tells the shared telemetry: its sessions, challenges and solves (D-156).

The service counts on these meters as things happen:

- ``gateway.session.changes``: sessions ``created`` (``gateway.session.reason``: for a
  ``client`` or the gateway's ``pool``), ``replaced`` (the policy's reason), ``ended``
  (why: ``closed`` by the client, ``idle``, ``replaced``, ``route_moved``, ...) and
  ``failed`` to open (the error's code), by site;
- ``gateway.challenges``: protection pages the service saw in an answer, by site,
  ``gateway.challenge.verdict`` (``challenge`` or ``blocked``) and
  ``gateway.challenge.action``, what the policy did (``solve``, ``replace``, ...);
- ``gateway.captcha.solves`` and ``gateway.captcha.solve.duration``: CAPTCHA solves by
  site, service (``gateway.solver``), protection (``gateway.captcha.kind``) and outcome,
  a failure with its code in ``error.type`` and, when the service named a reason, the
  service's own code in ``gateway.captcha.provider_error`` (a closed list, else ``other``);
- ``gateway.captcha.cost``: USD of the solves that ended ``done``, by site and service, at
  the prices in ``REQUEST_GATEWAY_SOLVE_PRICES`` (``capzy=0.0012,captcha_ai=0``). A
  service without a price has no cost series: unknown, not zero.

``gateway.solver.available`` (1 or 0 by site and service: set aside after failures or
not) is a gauge. The exporter reads it from its own thread, so it reads the snapshot
``refresh`` takes on the service's loop every second. Attributes are sites, services,
states and error codes: never a session id, a route, an address or a URL.
"""
import math
import os

from opentelemetry import metrics
from opentelemetry.metrics import Observation

from request_gateway.shared import jsonlog

SITE = 'gateway.site'
SOLVER = 'gateway.solver'
KIND = 'gateway.captcha.kind'
OUTCOME = 'gateway.outcome'
ERROR = 'error.type'
PROVIDER_ERROR = 'gateway.captcha.provider_error'
STATE = 'gateway.session.state'
REASON = 'gateway.session.reason'
VERDICT = 'gateway.challenge.verdict'
ACTION = 'gateway.challenge.action'
PRICES = 'REQUEST_GATEWAY_SOLVE_PRICES'


def solve_prices(text):
    """``service=usd`` pairs, comma-separated: USD per solve that ended ``done``.

    A malformed pair is left out and named in one log event: a typo in a price must
    not stop the gateway."""
    prices, bad = {}, []
    for item in (text or '').split(','):
        name, sep, value = item.strip().partition('=')
        if not item.strip():
            continue
        try:
            price = float(value)
        except ValueError:
            price = None
        if not sep or not name.strip() or price is None or not math.isfinite(price) or price < 0:
            bad.append(name.strip() or item.strip()[:40])
            continue
        prices[name.strip()] = price
    if bad:
        jsonlog.event('sessions', 'solve_prices_invalid', entries=bad)
    return prices


class SessionTelemetry:
    """The session service's meters. ``meter``: the one to use; the global one by default.
    ``prices``: USD per solve by service; from ``REQUEST_GATEWAY_SOLVE_PRICES`` by default."""

    def __init__(self, meter=None, *, prices=None):
        meter = meter or metrics.get_meter('request_gateway.session_manager')
        self.prices = solve_prices(os.environ.get(PRICES)) if prices is None else dict(prices)
        # [(value, attributes)] of gateway.solver.available, replaced whole by ``refresh``.
        self.available = []
        self.changes = meter.create_counter(
            'gateway.session.changes', unit='{session}',
            description='Sessions created, replaced, ended and failed to open')
        self.challenges = meter.create_counter(
            'gateway.challenges', unit='{challenge}',
            description='Protection pages in answers, by verdict and what the service did')
        self.solves = meter.create_counter(
            'gateway.captcha.solves', unit='{solve}', description='CAPTCHA solves by service and outcome')
        self.solve_duration = meter.create_histogram(
            'gateway.captcha.solve.duration', unit='s', description='How long a CAPTCHA solve took')
        self.cost = meter.create_counter(
            'gateway.captcha.cost', unit='USD', description='What the solves that ended done cost')
        # A flag has no unit: with "1" Prometheus would add _ratio to the name.
        meter.create_observable_gauge(
            'gateway.solver.available', [self._observe_available],
            description='1 when a site may use the service, 0 while it is set aside')

    def _observe_available(self, options):
        return [Observation(value, attributes) for value, attributes in self.available]

    def refresh(self, service):
        """Take the snapshot the gauge reads: each solvable site's services, set aside or not."""
        rotation = service.rotation
        now = rotation.wall_clock()
        available = []
        for site in service.sites.values():
            for solver in rotation.order(site):
                until = rotation.aside.get((site.name, solver))
                closed = until is not None and until > now or rotation.paused(site, solver)
                available.append((0 if closed else 1, {SITE: site.name, SOLVER: solver}))
        self.available = available

    def changed(self, site, state, reason=None):
        """A session of ``site`` was ``created``, ``replaced``, ``ended`` or ``failed`` to open."""
        attributes = {SITE: site, STATE: state}
        if reason:
            attributes[REASON] = reason
        self.changes.add(1, attributes)

    def challenged(self, site, verdict, action):
        """An answer of ``site`` was a ``challenge`` or ``blocked``; the policy chose ``action``."""
        self.challenges.add(1, {SITE: site, VERDICT: verdict, ACTION: action})

    def solved(self, site, report):
        """A solve ended: ``report`` is a resource session's ``solve`` (service, kind, seconds,
        outcome, error and, if the service named one, its ``provider_error``)."""
        solver = report.get('service') or 'unknown'
        attributes = {SITE: site, SOLVER: solver, KIND: report.get('kind') or 'unknown',
                      OUTCOME: report['outcome']}
        if report.get('seconds') is not None:
            self.solve_duration.record(report['seconds'], attributes)
        if report.get('error'):
            attributes = {**attributes, ERROR: report['error']}
        if report.get('provider_error'):
            attributes = {**attributes, PROVIDER_ERROR: report['provider_error']}
        self.solves.add(1, attributes)
        if report['outcome'] == 'done' and solver in self.prices:
            self.cost.add(self.prices[solver], {SITE: site, SOLVER: solver})
