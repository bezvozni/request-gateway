"""What the route provider tells the shared telemetry: its routes, by provider (D-156)."""
import collections
import contextlib
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import make_mocked_request
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

import yaml

from request_gateway.route_provider.vpn_hub.server import VPNHub, VPNHubError
from request_gateway.route_provider.vpn_hub.telemetry import HubTelemetry

from tests.support import ROOT


def route(name, port, **extra):
    return {'id': name, 'upstream': f'http://127.0.0.1:{port}', **extra}


class HubTelemetryTests(unittest.IsolatedAsyncioTestCase):
    """Gauges by provider from the table, counters from what the Hub does (D-156)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hub = VPNHub({}, Path(self.temp.name))
        # No watcher runs and nothing is saved: the test drives the table itself.
        self.hub.stop_event.set()
        self.reader = InMemoryMetricReader()
        self.hub.telemetry = HubTelemetry(MeterProvider(metric_readers=[self.reader]).get_meter('test'))

    def push(self, name, items):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.hub.apply_pushed_routes(name, items)

    def set(self, route_id, healthy=True, exit_ip=None, **config):
        provider = self.hub.providers[route_id]
        provider.healthy, provider.exit_ip = healthy, exit_ip
        provider.config.update(config)
        return provider

    def points(self, name):
        """{attributes as sorted pairs: value (a histogram: its count)} of metric ``name``."""
        found = {}
        data = self.reader.get_metrics_data()
        for resource in data.resource_metrics if data else ():
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name == name:
                        for point in metric.data.data_points:
                            value = point.count if hasattr(point, 'count') else point.value
                            found[tuple(sorted(point.attributes.items()))] = value
        return found

    @staticmethod
    def key(**attributes):
        names = {'provider': 'gateway.route.provider', 'state': 'gateway.route.state',
                 'reason': 'gateway.route.reason', 'outcome': 'gateway.outcome',
                 'error': 'error.type', 'direction': 'network.io.direction'}
        return tuple(sorted((names[name], value) for name, value in attributes.items()))

    def test_gauges_count_routes_and_unique_exits_by_provider(self):
        self.push('psiphon', [route('psiphon-0', 18100), route('psiphon-1', 18101), route('psiphon-2', 18102)])
        self.push('opera', [route('opera-0', 18200), route('opera-1', 18201)])
        self.push('hide_me', [])
        self.set('psiphon-0', exit_ip='198.51.100.1').connections = 3
        self.set('psiphon-1', exit_ip='198.51.100.1')
        self.set('psiphon-2', healthy=False)
        # Opera shares an exit with Psiphon; its second route is healthy but not handed out.
        self.set('opera-0', exit_ip='198.51.100.1')
        self.set('opera-1', exit_ip='198.51.100.2', auto_select=False)
        self.hub.lifetimes.lives['psiphon'] = collections.deque([10, 20, 30])
        self.hub.traffic['psiphon'] = {'up': 5, 'down': 7, 'connections': 1}
        self.hub.telemetry.refresh(self.hub)

        key = self.key
        self.assertEqual(self.points('gateway.routes'), {
            key(provider='psiphon', state='configured'): 3, key(provider='psiphon', state='healthy'): 2,
            key(provider='psiphon', state='available'): 2,
            key(provider='opera', state='configured'): 2, key(provider='opera', state='healthy'): 2,
            key(provider='opera', state='available'): 1,
            # A provider that sent an empty list has zeros; one that never sent has no series.
            key(provider='hide_me', state='configured'): 0, key(provider='hide_me', state='healthy'): 0,
            key(provider='hide_me', state='available'): 0})
        self.assertEqual(self.points('gateway.route.ips'), {
            key(provider='psiphon', state='healthy'): 1, key(provider='psiphon', state='available'): 1,
            key(provider='opera', state='healthy'): 2, key(provider='opera', state='available'): 1,
            key(provider='hide_me', state='healthy'): 0, key(provider='hide_me', state='available'): 0})
        # The exit Opera and Psiphon share counts once across providers.
        self.assertEqual(self.points('gateway.route.exits'), {key(state='healthy'): 2, key(state='available'): 1})
        self.assertEqual(self.points('gateway.route.connections'), {
            key(provider='psiphon'): 3, key(provider='opera'): 0, key(provider='hide_me'): 0})
        self.assertEqual(self.points('gateway.route.lifetime'), {key(provider='psiphon'): 20})
        self.assertEqual(self.points('gateway.route.traffic'), {
            key(provider='psiphon', direction='transmit'): 5, key(provider='psiphon', direction='receive'): 7})

    def test_the_gauges_read_the_last_snapshot_not_the_live_table(self):
        self.push('psiphon', [route('psiphon-0', 18100)])
        self.hub.telemetry.refresh(self.hub)
        self.push('psiphon', [route('psiphon-0', 18100), route('psiphon-1', 18101)])
        self.assertEqual(self.points('gateway.routes')[self.key(provider='psiphon', state='configured')], 1)
        self.hub.telemetry.refresh(self.hub)
        self.assertEqual(self.points('gateway.routes')[self.key(provider='psiphon', state='configured')], 2)

    def test_changes_count_routes_added_ended_and_why(self):
        key = self.key
        self.push('psiphon', [route('psiphon-0', 18100), route('psiphon-1', 18101)])
        # psiphon-0 comes back on another upstream: a new route; psiphon-1 is gone.
        self.push('psiphon', [route('psiphon-0', 18110)])
        self.push('tor', [route('tor-0', 19050, ends_at=time.time() + 60)])
        self.hub.providers['tor-0'].ends = time.time() - 1
        self.hub.prune()
        self.hub.config['provider_silence_seconds'] = 60
        with contextlib.redirect_stdout(io.StringIO()):
            self.hub.forget_silent_providers(time.time() + 61)
        self.assertEqual(self.points('gateway.route.changes'), {
            key(provider='psiphon', state='added'): 3, key(provider='tor', state='added'): 1,
            key(provider='psiphon', state='ended', reason='route_changed'): 1,
            key(provider='psiphon', state='ended', reason='route_removed'): 1,
            key(provider='tor', state='ended', reason='route_ended'): 1,
            key(provider='psiphon', state='ended', reason='provider_silent'): 1})

    async def test_checks_count_outcomes_and_a_moved_exit(self):
        key = self.key
        self.push('psiphon', [route('psiphon-0', 18100)])
        provider = self.hub.providers['psiphon-0']
        found = AsyncMock(side_effect=['198.51.100.1', '198.51.100.2', TimeoutError()])
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=found):
            for _ in range(3):
                await self.hub.check(provider)
        self.assertEqual(self.points('gateway.route.checks'), {
            key(provider='psiphon', outcome='done'): 2,
            key(provider='psiphon', outcome='failed', error='TimeoutError'): 1})
        self.assertEqual(self.points('gateway.route.check.duration'), {
            key(provider='psiphon', outcome='done'): 2, key(provider='psiphon', outcome='failed'): 1})
        self.assertEqual(self.points('gateway.route.changes')[key(provider='psiphon', state='moved')], 1)

    async def test_next_counts_routes_handed_out_and_refusals(self):
        key = self.key
        self.push('psiphon', [route('psiphon-0', 18100)])
        self.set('psiphon-0', exit_ip='198.51.100.1')
        given = await self.hub.next_route({'domains': ['example.com']})
        self.assertEqual(given['id'], 'psiphon-0')
        self.set('psiphon-0', healthy=False)
        for payload in ({'domains': ['example.com']}, {'domains': ['a/b']}):
            with self.assertRaises(VPNHubError):
                await self.hub.next_route(payload)
        self.assertEqual(self.points('gateway.route.leases'), {
            key(provider='psiphon', outcome='done'): 1,
            key(outcome='failed', error='no_healthy_provider'): 1,
            key(outcome='failed', error='invalid_domains'): 1})

    def test_without_an_sdk_the_meters_do_nothing(self):
        hub = VPNHub({}, Path(self.temp.name))
        hub.stop_event.set()
        with contextlib.redirect_stdout(io.StringIO()):
            hub.apply_pushed_routes('psiphon', [route('psiphon-0', 18100)])
        hub.telemetry.refresh(hub)
        hub.retire_provider(hub.providers['psiphon-0'])
        self.assertEqual(hub.providers, {})


class APIPathTests(unittest.IsolatedAsyncioTestCase):
    """Each API path has its route, so spans and request metrics name the endpoint (D-156)."""

    async def test_paths_resolve_to_their_endpoint(self):
        with tempfile.TemporaryDirectory() as root:
            app = VPNHub({}, Path(root)).api_app()
        for method, path, endpoint in (
                ('POST', '/v1/routes/next', '/v1/routes/next'), ('GET', '/v1/routes/watch', '/v1/routes/watch'),
                ('GET', '/v1/routes/opera-eu', '/v1/routes/{id}'), ('GET', '/v1/routes', '/v1/routes'),
                ('PUT', '/v1/providers/opera/routes', '/v1/providers/{name}/routes'),
                ('GET', '/v1/unknown', '/{path}')):
            with self.subTest(path=path):
                match = await app.router.resolve(make_mocked_request(method, path))
                self.assertEqual(match.route.resource.canonical, endpoint)


class ComposeTelemetryTests(unittest.TestCase):
    """The stack starts the route provider under ``opentelemetry-instrument`` (D-156)."""

    def test_the_route_provider_runs_instrumented_as_vpn_hub(self):
        routes = yaml.safe_load((ROOT / 'compose.yaml').read_text(encoding='utf-8'))['services']['routes']
        # "--" keeps the Hub's --config from opentelemetry-instrument's own options.
        self.assertEqual(routes['command'][:3], ['opentelemetry-instrument', '--', 'python'])
        environment = routes['environment']
        self.assertEqual(environment['OTEL_SERVICE_NAME'], 'vpn-hub')
        self.assertIn('service.namespace=coding-agents', environment['OTEL_RESOURCE_ATTRIBUTES'])
        self.assertEqual(environment['OTEL_EXPORTER_OTLP_PROTOCOL'], 'http/protobuf')
        self.assertIn('host.docker.internal:host-gateway', routes['extra_hosts'])


if __name__ == '__main__':
    unittest.main()
