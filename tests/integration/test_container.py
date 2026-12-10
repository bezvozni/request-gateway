"""What the gateway needs to run in a Linux container next to a Hub on the Windows host."""
import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from request_gateway.server import build_app
from request_gateway.human_emulator import credentials
from request_gateway.route_provider.vpn_hub.client import VPNHubClient


class HubAddressTests(unittest.TestCase):
    def test_default_stays_on_loopback_without_rewriting(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('VPN_HUB_URL', None)
            client = VPNHubClient()
        self.assertEqual(client.api_url, 'http://127.0.0.1:18889')
        route = {'id': 'warp', 'proxy_url': 'http://warp@127.0.0.1:18888'}
        self.assertEqual(client._relocate(route), route)

    def test_container_address_moves_only_the_proxy_host(self):
        with patch.dict(os.environ, {'VPN_HUB_URL': 'http://host.docker.internal:18889/'}):
            client = VPNHubClient()
        self.assertEqual(client.api_url, 'http://host.docker.internal:18889')
        body = {'ready': True, 'routes': [{'id': 'warp', 'proxy_url': 'http://warp@127.0.0.1:18888',
                                           'exit_ip': '127.0.0.1'}],
                'speed_url': 'http://speed.example:8080/'}
        moved = client._relocate(body)
        self.assertEqual(moved['routes'][0]['proxy_url'], 'http://warp@host.docker.internal:18888')
        self.assertEqual((moved['routes'][0]['id'], moved['routes'][0]['exit_ip']), ('warp', '127.0.0.1'))
        # Only a route's proxy is on the provider's loopback: other addresses stay.
        self.assertEqual(moved['speed_url'], body['speed_url'])

    def test_compose_client_uses_the_proxys_own_port_and_keeps_the_hosts(self):
        # The route provider reports the published port; inside Compose the proxy listens on 18888.
        with patch.dict(os.environ, {'VPN_HUB_URL': 'http://routes:18889', 'VPN_HUB_PROXY_PORT': '18888'}):
            client = VPNHubClient()
        route = client._relocate({'id': 'warp', 'proxy_url': 'http://warp@127.0.0.1:28888'})
        self.assertEqual(route['proxy_url'], 'http://warp@routes:18888')
        # The address a client on the host uses, for whoever hands the route on.
        self.assertEqual(route['host_proxy_url'], 'http://warp@127.0.0.1:28888')
        for bad in ('0', '70000', 'port'):
            with self.subTest(bad=bad), patch.dict(os.environ, {'VPN_HUB_PROXY_PORT': bad}):
                with self.assertRaises(ValueError):
                    VPNHubClient('http://routes:18889')


class SecretFileTests(unittest.TestCase):
    def test_key_from_mounted_secret_file(self):
        with tempfile.TemporaryDirectory() as root:
            secret = Path(root) / 'capsolver'
            secret.write_text('CAP-0123\n', encoding='utf-8')
            with patch.dict(os.environ, {'CAPSOLVER_API_KEY': '', 'CAPSOLVER_API_KEY_FILE': str(secret)}):
                self.assertTrue(credentials.configured('capsolver'))
                self.assertEqual(credentials.load('capsolver'), 'CAP-0123')

    def test_missing_secret_file_is_unavailable_not_a_crash(self):
        with patch.dict(os.environ, {'CAPSOLVER_API_KEY': '', 'CAPSOLVER_API_KEY_FILE': '/nonexistent/key'}):
            with self.assertRaises(credentials.SolverCredentialsUnavailable):
                credentials.load('capsolver')


class SignalDrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_sigterm_path_is_the_shutdown_drain(self):
        class Service:
            sessions = {}
        client = TestClient(TestServer(build_app(Service())))
        await client.start_server()
        try:
            client.server.app['drain']()           # what SIGTERM calls in a container
            health = await (await client.get('/v1/health')).json()
            self.assertEqual((health['draining'], health['ok']), (True, False))
            refused = await client.get('/v1/sessions')
            self.assertEqual(refused.status, 503)
            await asyncio.wait_for(client.server.app['stop'].wait(), 2)
        finally:
            await client.close()


class HubContainerConfigTests(unittest.TestCase):
    def test_private_upstreams_blocked_by_default_and_allowed_on_opt_in(self):
        from request_gateway.route_provider.vpn_hub.server import VPNHub
        with tempfile.TemporaryDirectory() as root:
            base = {'providers': [{'id': 'opera-eu', 'service': 'opera', 'upstream': 'http://opera:18081'}]}
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('VPN_HUB_ALLOW_PRIVATE_UPSTREAMS', None)
                with self.assertRaisesRegex(ValueError, 'upstream_must_be_loopback'):
                    VPNHub(base, root=root)
            with patch.dict(os.environ, {'VPN_HUB_ALLOW_PRIVATE_UPSTREAMS': '1', 'VPN_HUB_HOST': '0.0.0.0'}):
                hub = VPNHub(base, root=root)
                self.assertEqual(hub.bind_host, '0.0.0.0')
                self.assertIn('opera-eu', hub.providers)
            # Dotted external hostnames and public IPs remain rejected even with opt-in.
            with patch.dict(os.environ, {'VPN_HUB_ALLOW_PRIVATE_UPSTREAMS': '1'}):
                for bad in ('http://example.com:8080', 'http://8.8.8.8:8080'):
                    with self.assertRaisesRegex(ValueError, 'upstream_must_be_loopback'):
                        VPNHub({'providers': [{'id': 'bad', 'upstream': bad}]}, root=root)

    def test_providers_send_container_upstreams_and_never_a_command(self):
        # The providers send their routes: a container's name is an upstream there,
        # a program to run never is.
        import contextlib
        import io
        from request_gateway.route_provider.vpn_hub.server import VPNHub, VPNHubError
        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {'VPN_HUB_ALLOW_PRIVATE_UPSTREAMS': '1'}):
                hub = VPNHub({'providers': []}, root=root)
            with patch.object(hub, 'watch_route'), patch.object(hub, 'schedule_check_save'), \
                    contextlib.redirect_stdout(io.StringIO()):
                hub.apply_pushed_routes('psiphon', [{'id': 'ps-0', 'upstream': 'http://psiphon:18100'}])
                self.assertEqual(hub.providers['ps-0'].service, 'psiphon')
                with self.assertRaises(VPNHubError) as caught:
                    hub.apply_pushed_routes('psiphon', [
                        {'id': 'bad-cmd', 'upstream': 'http://127.0.0.1:18100', 'command': ['sh', '-c', 'id']}])
            self.assertEqual(caught.exception.code, 'invalid_route')
            self.assertNotIn('bad-cmd', hub.providers)


class RouteSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_session_manager_asks_only_the_route_provider_with_the_sites_domains(self):
        # The route provider chooses Tor or VPN by the domains; the session manager
        # neither knows Tor nor falls back on its own.
        from request_gateway.session_manager.service import SessionService
        asked = []

        class Routes:
            def next(self, *, exclude=(), domains=(), source=None):
                asked.append((tuple(domains), source))
                return {'id': 'tor-198-51-100-5', 'service': 'tor', 'exit_ip': '198.51.100.5',
                        'latency_ms': 900, 'ends_at': 9999999999,
                        'proxy_url': 'http://tor-198-51-100-5@127.0.0.1:18888'}

        class FakeHandle:
            solved, context = False, None

            def __init__(self, route):
                self.route = route

            async def open(self):
                pass

            def snapshot(self):
                return {'cookies': [], 'user_agent': None}

            async def close(self):
                pass

        service = SessionService(hub=Routes(), make_handle=lambda site, url, *, route, **kw: FakeHandle(route))
        self.assertEqual((await service.create('trends'))['route'], 'tor-198-51-100-5')
        self.assertEqual(asked, [(('trends.google.com', 'google.com'), None)])


class SolverStateDirTests(unittest.TestCase):
    def test_state_dir_env_routes_all_solvers_and_preserves_pending_records(self):
        import json
        from request_gateway.human_emulator.tasks.base import default_state_dir
        from request_gateway.human_emulator.solvers.capsolver import CapSolverClient
        from request_gateway.human_emulator.solvers.captcha_ai import CaptchaAIClient
        from request_gateway.human_emulator.solvers.capzy import CapzyClient
        from request_gateway.human_emulator.solvers.the_impulse import ImpulseClient

        class DummySession:
            trust_env = False
            proxies = {}

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('REQUEST_GATEWAY_STATE_DIR', None)
            self.assertEqual(default_state_dir('capsolver').parts[-3:], ('solvers', 'capsolver', 'state'))

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            with patch.dict(os.environ, {'REQUEST_GATEWAY_STATE_DIR': str(root_path)}):
                for cls in (CapSolverClient, CaptchaAIClient, CapzyClient, ImpulseClient):
                    solver = cls('fake-key', session=DummySession(), sleep=lambda _: None)
                    expected_dir = root_path / 'human_emulator' / 'solvers' / cls.service / 'state'
                    self.assertEqual(solver._parallel_root, expected_dir)

                # Simulate an interrupted pending task before container restart, then verify preservation.
                slot0 = root_path / 'human_emulator' / 'solvers' / 'capsolver' / 'state' / 'parallel' / 'slot-0.json'
                slot0.parent.mkdir(parents=True, exist_ok=True)
                slot0.write_text(json.dumps({
                    'service': 'capsolver', 'status': 'pending', 'task_id': 'task-crash-1',
                }), encoding='utf-8')

                fresh = CapSolverClient('fake-key', session=DummySession(), sleep=lambda _: None)
                fresh.deadline = fresh.clock() + 120
                with fresh._guard():
                    fresh._write(status='terminal', outcome='ready', task_id='task-next-2')
                preserved = list((slot0.parents[1] / 'unknown-outcomes').glob('slot-0-*/original.json'))
                self.assertEqual(len(preserved), 1)
                self.assertEqual(json.loads(preserved[0].read_text(encoding='utf-8'))['task_id'], 'task-crash-1')


class GatewayWritableStateTests(unittest.TestCase):
    def test_state_dir_env_redirects_all_solver_journals_into_mounted_state_volume(self):
        from request_gateway.human_emulator.tasks.base import default_state_dir
        from request_gateway.session_manager.solving import bound
        CapSolverUpworkSolver = bound('upwork', 'capsolver')
        from request_gateway.session_manager.solving import CaptchaAISolver
        CapzyFiverrSolver = bound('fiverr', 'capzy')
        from request_gateway.session_manager.solving import ImpulseSolver

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('REQUEST_GATEWAY_STATE_DIR', None)
            self.assertTrue(str(default_state_dir('capsolver')).replace('\\', '/').endswith('solvers/capsolver/state'))

        class DummySession:
            trust_env = False
            proxies = {}

        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {'REQUEST_GATEWAY_STATE_DIR': root}):
                for cls, svc in (
                    (CapSolverUpworkSolver, 'capsolver'),
                    (CaptchaAISolver, 'captcha_ai'),
                    (CapzyFiverrSolver, 'capzy'),
                    (ImpulseSolver, 'the_impulse'),
                ):
                    solver = cls('fixture-key', session=DummySession())
                    expected = Path(root) / 'human_emulator' / 'solvers' / svc / 'state'
                    self.assertEqual(solver._parallel_root, expected)


if __name__ == '__main__':
    unittest.main()
