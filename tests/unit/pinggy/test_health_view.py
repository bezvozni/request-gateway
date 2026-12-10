"""The tunnel's health in the pinggy service's status; reading it never performs network checks."""
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from request_gateway.pinggy.entry import PinggyEntry
from request_gateway.pinggy.tunnel import PinggyTunnel, external_health_view


class ExternalHealthViewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.hub = PinggyEntry({}, Path(self.temp.name), routes=object())

    def test_api_matches_the_tunnel_without_new_probe(self):
        tunnel = self.hub.tunnel = PinggyTunnel(Path(self.temp.name)/'pinggy', 18887, {})
        tunnel.host, tunnel.port = 'private-fixture.pinggy.io', 1234
        tunnel.process = SimpleNamespace(poll=lambda: None)
        tunnel._health_endpoint = (tunnel.process, tunnel.host, tunnel.port)
        tunnel._health_task = SimpleNamespace(done=lambda: False)
        now = time.monotonic()
        tunnel._health_checked = now-2.5
        for failure in ('external_dns_unavailable', None):
            with self.subTest(failure=failure):
                tunnel.health_error = failure
                with patch('request_gateway.pinggy.tunnel.time.monotonic', return_value=now),                         patch.object(tunnel, 'refresh_health', new=AsyncMock()) as refresh,                         patch.object(tunnel, '_probe_endpoint', new=AsyncMock()) as probe,                         patch('socket.getaddrinfo', side_effect=AssertionError('status resolved DNS')):
                    expected = tunnel.health_status()
                    public = self.hub.status()['external_health']
                    self.assertEqual(public, expected)
                    self.assertTrue(expected['checking'])
                    self.assertEqual(expected['age_seconds'], 2.5)
                    refresh.assert_not_called()
                    probe.assert_not_called()
                    self.assertNotIn(tunnel.host, json.dumps(public))

    def test_absent_or_unsupported_tunnel_is_unknown(self):
        for tunnel in (None, SimpleNamespace(ready=lambda: False),
                SimpleNamespace(ready=lambda: False, health_status='not-callable')):
            with self.subTest(tunnel_type=type(tunnel).__name__):
                self.hub.tunnel = tunnel
                self.assertIsNone(self.hub.status()['external_health'])

    def test_closed_projection_drops_endpoints_credentials_and_raw_errors(self):
        secret = 'fixture-password-and-key'
        raw = dict(ready=False, alive=True, error='http://'+secret+'@private-host.invalid:1234',
                   age_seconds=1.5, checking=False, host='private-host.invalid', port=1234,
                   password=secret, key=secret, proxy_url=secret)
        self.hub.tunnel = SimpleNamespace(ready=lambda: False,
                                          health_status=Mock(return_value=raw))
        public = self.hub.status()['external_health']
        self.assertEqual(set(public), {'ready', 'alive', 'error', 'age_seconds', 'checking'})
        self.assertEqual(public['error'], 'error')
        text = json.dumps(public)
        self.assertNotIn(secret, text)
        self.assertNotIn('private-host', text)
        public['error'] = 'changed'
        self.assertNotEqual(raw['error'], 'changed')

    def test_known_health_error_keeps_its_closed_code(self):
        value = dict(ready=False, alive=True, error='external_endpoint_stale', age_seconds=31.0, checking=False)
        self.hub.tunnel = SimpleNamespace(ready=lambda: False, health_status=lambda: value)
        self.assertEqual(self.hub.status()['external_health'], value)

    def test_invalid_snapshot_types_stay_unknown_and_finite(self):
        for age in (float('nan'), float('inf'), -1, True, 'private'):
            snapshot = dict(ready=1, alive='yes', error=['private'], age_seconds=age, checking=0)
            tunnel = SimpleNamespace(health_status=lambda: snapshot)
            value = external_health_view(tunnel)
            self.assertIsNone(value['ready'])
            self.assertIsNone(value['alive'])
            self.assertIsNone(value['checking'])
            self.assertIsNone(value['age_seconds'])
            self.assertEqual(value['error'], 'error')
            json.dumps(value, allow_nan=False)
        self.assertIsNone(external_health_view(SimpleNamespace(health_status=lambda: [])))
        self.assertIsNone(external_health_view(SimpleNamespace(
            health_status=Mock(side_effect=RuntimeError('private endpoint detail')))))


if __name__ == '__main__': unittest.main()
