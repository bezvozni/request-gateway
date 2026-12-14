"""What the gateway tells the shared telemetry: its fetches and sessions (D-156).

Counted as they happen, by site (``gateway.site``; ``unknown`` for a URL of no site):

- ``gateway.requests``: fetches by ``gateway.outcome``: ``done`` (a page), or
  ``unavailable`` and ``failed`` as the API answers them, with the failure's code in
  ``error.type`` (``pool_busy``, ``rate_limited``, ``request_failed``, ...);
- ``gateway.request.duration``: how long a fetch took, by site and outcome;
- ``gateway.requests.active``: fetches in progress.

Gauges, read from the snapshot ``refresh`` takes on the gateway's loop every second (the
exporter reads them from its own thread, which must not walk the live tables):

- ``gateway.sessions``: sessions by site and ``gateway.session.state``: ``busy`` (a pool
  session serving a request), ``idle`` (a pool session free) or ``held`` (a client's own);
- ``gateway.draining``: 1 while the gateway finishes its work before it stops.

The session service counts its own (``session_manager/telemetry.py``). A fetch's spans:
the API's SERVER span, which gets the site and outcome, then ``session acquire`` and
``page fetch`` (``gateway.py``) with the session service's spans below them.
Attributes are sites, states and codes: never a key, a session id, a route or a URL.
"""
import contextlib
import time

from opentelemetry import metrics
from opentelemetry import trace
from opentelemetry.metrics import Observation

from request_gateway.errors import FetchFailed

SITE = 'gateway.site'
OUTCOME = 'gateway.outcome'
ERROR = 'error.type'
STATE = 'gateway.session.state'
STATES = ('busy', 'idle', 'held')


def error_type(code):
    """A failure's code without its detail: ``request_failed:ConnectionError`` is ``request_failed``."""
    return str(code).split(':', 1)[0]


class GatewayTelemetry:
    """The gateway's meters. ``meter``: the one to use; the global one by default."""

    def __init__(self, meter=None, *, clock=time.monotonic):
        meter = meter or metrics.get_meter('request_gateway')
        self.clock = clock
        # [(value, attributes)] of gateway.sessions and the draining flag, replaced by ``refresh``.
        self.sessions, self.draining = [], 0
        self.requests = meter.create_counter(
            'gateway.requests', unit='{request}', description='Fetches by site and outcome')
        self.duration = meter.create_histogram(
            'gateway.request.duration', unit='s', description='How long a fetch took')
        self.active = meter.create_up_down_counter(
            'gateway.requests.active', unit='{request}', description='Fetches in progress')
        meter.create_observable_gauge(
            'gateway.sessions', [self._observe_sessions], unit='{session}',
            description='Sessions by site and state')
        # A flag has no unit: with "1" Prometheus would name it gateway_draining_ratio.
        meter.create_observable_gauge(
            'gateway.draining', [self._observe_draining],
            description='1 while the gateway finishes its work before it stops')

    def _observe_sessions(self, options):
        return [Observation(value, attributes) for value, attributes in self.sessions]

    def _observe_draining(self, options):
        return [Observation(self.draining)]

    @contextlib.contextmanager
    def request(self, site):
        """Count one fetch of ``site``: in progress while the block runs, then its outcome.

        The current span, the API's SERVER span, gets the site and the outcome too."""
        attributes = {SITE: site}
        self.active.add(1, attributes)
        started = self.clock()
        outcome, error = 'failed', None
        try:
            yield
            outcome = 'done'
        except FetchFailed as failure:
            outcome, error = failure.outcome, error_type(failure.code)
            raise
        except BaseException as failure:
            error = type(failure).__name__
            raise
        finally:
            self.active.add(-1, attributes)
            labels = {SITE: site, OUTCOME: outcome}
            self.duration.record(max(0.0, self.clock() - started), labels)
            if error:
                labels = {**labels, ERROR: error}
            self.requests.add(1, labels)
            trace.get_current_span().set_attributes(labels)

    def refresh(self, gateway):
        """Take the snapshot the gauges read: sessions by site and state, and the drain."""
        service, busy = gateway.service, gateway.pool.busy
        counts = {(site, state): 0 for site in service.sites for state in STATES}
        for session_id, session in list(service.sessions.items()):
            if session.heartbeat_seconds is not None:
                state = 'held'
            else:
                state = 'busy' if session_id in busy else 'idle'
            key = (session.site.name, state)
            counts[key] = counts.get(key, 0) + 1
        self.sessions = [(count, {SITE: site, STATE: state}) for (site, state), count in sorted(counts.items())]
        self.draining = int(bool(gateway.draining))
