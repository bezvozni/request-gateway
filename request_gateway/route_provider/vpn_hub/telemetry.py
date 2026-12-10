"""What the route provider tells the shared telemetry: its routes, by provider (D-156).

``opentelemetry-instrument`` starts the process in its container (``compose.yaml``): it
sets up the SDK from the ``OTEL_*`` settings and sends to the shared collector. Without
it, or with ``OTEL_SDK_DISABLED=true``, the meters here do nothing and the Hub runs the
same. The API's requests are spans of the aiohttp instrumentation; the Hub adds these
metrics:

- ``gateway.routes``: routes by provider and state: ``configured`` (in the table),
  ``healthy`` (passed its last check) and ``available`` (listed: ``next`` may give it);
- ``gateway.route.ips``: unique exit IPs by provider, ``healthy`` and ``available``;
- ``gateway.route.exits``: unique exit IPs across all providers, the same two states. An
  exit two providers share counts once here, and once for each of them above;
- ``gateway.route.lifetime``: each provider's median route life (``lifetimes.py``);
- ``gateway.route.connections``: open proxy connections, by provider;
- ``gateway.route.traffic``: client payload bytes since the start, by provider and
  direction (``transmit``: to the site, ``receive``: from it);
- ``gateway.route.checks`` and ``gateway.route.check.duration``: health checks, by
  provider and outcome;
- ``gateway.route.changes``: routes ``added``, ``ended`` (``gateway.route.reason`` says
  why) and ``moved`` to another exit, by provider;
- ``gateway.route.leases``: routes ``next`` handed out, by provider, or refused with the
  error. Nothing is held (D-154), so a lease has no duration and none is active.

A provider not heard from has no series: unknown, not zero, as in ``capacity``. The
exporter reads the gauges from its own thread, which must not walk the live table: they
read the snapshot the Hub's loop takes every second (``refresh``). Attributes are
providers, states, outcomes and error codes: never a route id, an address or a URL.
"""
from opentelemetry import metrics
from opentelemetry.metrics import Observation

PROVIDER = 'gateway.route.provider'
STATE = 'gateway.route.state'
REASON = 'gateway.route.reason'
OUTCOME = 'gateway.outcome'
ERROR = 'error.type'
DIRECTION = 'network.io.direction'


def empty_row():
    return {'configured': 0, 'healthy': 0, 'available': 0, 'connections': 0,
            'healthy_ips': set(), 'available_ips': set()}


class HubTelemetry:
    """The Hub's meters. ``meter``: the one to use; the global one by default."""

    def __init__(self, meter=None):
        meter = meter or metrics.get_meter('request_gateway.route_provider.vpn_hub')
        # Name -> [(value, attributes)], replaced whole by ``refresh``.
        self.snapshot = {}
        self.checks = meter.create_counter(
            'gateway.route.checks', unit='{check}', description='Health checks of routes')
        self.check_duration = meter.create_histogram(
            'gateway.route.check.duration', unit='s', description='How long a health check took')
        self.changes = meter.create_counter(
            'gateway.route.changes', unit='{route}', description='Routes added, ended and moved')
        self.leases = meter.create_counter(
            'gateway.route.leases', unit='{lease}', description='Routes handed out by next')
        for name, unit, description in (
                ('gateway.routes', '{route}', 'Routes by provider and state'),
                ('gateway.route.ips', '{ip}', 'Unique exit IPs by provider and state'),
                ('gateway.route.exits', '{ip}', 'Unique exit IPs across providers'),
                ('gateway.route.lifetime', 's', 'Median route life by provider'),
                ('gateway.route.connections', '{connection}', 'Open proxy connections')):
            meter.create_observable_gauge(name, [self.reader(name)], unit=unit, description=description)
        meter.create_observable_counter(
            'gateway.route.traffic', [self.reader('gateway.route.traffic')], unit='By',
            description='Client payload bytes through the proxy')

    def reader(self, name):
        def observe(options):
            return [Observation(value, attributes) for value, attributes in self.snapshot.get(name, ())]
        return observe

    def refresh(self, hub):
        """Take the snapshot the gauges report, on the Hub's loop."""
        services = set(hub.pushed)
        counts = {}
        exits = {'healthy': set(), 'available': set()}
        for provider in tuple(hub.providers.values()):
            services.add(provider.service)
            row = counts.setdefault(provider.service, empty_row())
            row['configured'] += 1
            row['connections'] += provider.connections
            if provider.healthy:
                row['healthy'] += 1
                if provider.exit_ip:
                    row['healthy_ips'].add(provider.exit_ip)
            if hub.route(provider.id) is provider:
                row['available'] += 1
                if provider.exit_ip:
                    row['available_ips'].add(provider.exit_ip)
        snapshot = {name: [] for name in (
            'gateway.routes', 'gateway.route.ips', 'gateway.route.exits', 'gateway.route.lifetime',
            'gateway.route.connections', 'gateway.route.traffic')}
        for service in sorted(services):
            row = counts.get(service) or empty_row()
            for state in ('configured', 'healthy', 'available'):
                snapshot['gateway.routes'].append((row[state], {PROVIDER: service, STATE: state}))
            for state in ('healthy', 'available'):
                snapshot['gateway.route.ips'].append((len(row[f'{state}_ips']), {PROVIDER: service, STATE: state}))
                exits[state] |= row[f'{state}_ips']
            snapshot['gateway.route.connections'].append((row['connections'], {PROVIDER: service}))
            median = hub.lifetimes.median(service)
            if median is not None:
                snapshot['gateway.route.lifetime'].append((median, {PROVIDER: service}))
        for state, found in exits.items():
            snapshot['gateway.route.exits'].append((len(found), {STATE: state}))
        for service, counter in sorted(hub.traffic.items()):
            for key, direction in (('up', 'transmit'), ('down', 'receive')):
                snapshot['gateway.route.traffic'].append(
                    (counter.get(key, 0), {PROVIDER: service, DIRECTION: direction}))
        self.snapshot = snapshot

    def checked(self, provider, seconds):
        """A health check of ``provider`` ended after ``seconds``."""
        attributes = {PROVIDER: provider.service, OUTCOME: 'done' if provider.healthy else 'failed'}
        self.check_duration.record(seconds, attributes)
        if not provider.healthy and provider.error:
            attributes[ERROR] = provider.error
        self.checks.add(1, attributes)

    def changed(self, service, change, reason=None):
        """A route of ``service`` was ``added``, ``ended`` (for ``reason``) or ``moved``."""
        attributes = {PROVIDER: service, STATE: change}
        if reason:
            attributes[REASON] = reason
        self.changes.add(1, attributes)

    def handed_out(self, service=None, error=None):
        """``next`` gave a route of ``service``, or refused with ``error``."""
        if error is None:
            self.leases.add(1, {PROVIDER: service, OUTCOME: 'done'})
        else:
            self.leases.add(1, {OUTCOME: 'failed', ERROR: error})
