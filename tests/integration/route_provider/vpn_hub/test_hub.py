import asyncio
import base64
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from request_gateway.route_provider.network import public_destination
from request_gateway.route_provider.vpn_hub.client import VPNHubClient
from request_gateway.route_provider.vpn_hub.server import VPNHub, VPNHubError
from request_gateway.route_provider.vpn_hub.lifetimes import MIN_SAMPLES, Lifetimes

from tests.support import ROOT
from tests.support.hub import settle_check_save


class Writer:
    """A connection's writer that notes its close."""
    def __init__(self, log, mark):
        self.log, self.mark = log, mark

    def close(self):
        self.log.append(self.mark)


async def public_destination_without_dns(host, port, allowed=()):
    """The destination rule without a DNS lookup: only the domain limits."""
    if allowed and not any(host == item or host.endswith('.' + item) for item in allowed):
        raise ValueError('denied_destination')


class HubTests(unittest.IsolatedAsyncioTestCase):
    """The Hub checks, lists, hands out and proxies routes, and holds none of them (D-154)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def hub(self, count=1):
        items = [dict(id=f'opera-{i}', service='opera', pool='opera-pool',
            upstream=f'http://127.0.0.1:{21000+i}', discovery_exit_ip=f'8.8.8.{i+1}') for i in range(count)]
        hub = VPNHub({'providers': items}, self.root)
        for p in hub.providers.values():
            p.healthy, p.exit_ip = True, p.config['discovery_exit_ip']
        # Runs before the temp directory cleanup: a check save still writing
        # checks.tmp in its thread would make that cleanup fail on Windows.
        self.addAsyncCleanup(settle_check_save, hub)
        return hub

    async def test_combined_cycle_checks_ip_latency_and_bandwidth_and_schedules_next(self):
        hub = self.hub()
        provider = next(iter(hub.providers.values()))
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value=provider.exit_ip)) as ip, \
                patch('request_gateway.route_provider.vpn_hub.speed.bandwidth', return_value={'download_mbps': 10, 'upload_mbps': 2, 'error': None}) as speed:
            started = time.time()
            await hub.check_connection(provider)
        ip.assert_awaited_once()
        self.assertEqual(speed.call_args.args[:3], (provider.upstream, 262144, 65536))
        self.assertTrue(provider.healthy)
        self.assertIsNotNone(provider.latency_ms)
        self.assertEqual(provider.speed['exit_ip'], provider.exit_ip)
        self.assertGreaterEqual(provider.next_check_at, started + 30)
        self.assertFalse(provider.checks)
        self.assertEqual(hub.status()['providers'][0]['next_check_at'], provider.next_check_at)

    async def test_combined_cycle_does_not_measure_failed_route(self):
        hub = self.hub()
        provider = next(iter(hub.providers.values()))
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(side_effect=ConnectionError)), \
                patch('request_gateway.route_provider.vpn_hub.speed.bandwidth') as speed:
            await hub.check_connection(provider)
        speed.assert_not_called()
        self.assertFalse(provider.healthy)
        self.assertGreater(provider.next_check_at, time.time())

    async def test_api_repairs_raw_socket_closed_while_server_flag_stays_true(self):
        hub=self.hub()
        app=web.Application();app.router.add_route('*','/{path:.*}',hub.api)
        runner=web.AppRunner(app);await runner.setup();hub.api_runner=runner
        hub.config['api_port']=0
        try:
            await hub.ensure_api_listener()
            hub.config['api_port']=hub.api_server.sockets[0].getsockname()[1]
            # CPython 3.11 Proactor closes this raw socket on accept OSError,
            # without calling Server.close() or clearing its is_serving flag.
            hub.api_server.sockets[0]._sock.close()
            self.assertTrue(hub.api_server.is_serving())
            self.assertTrue(await hub.ensure_api_listener())
            import aiohttp
            async with aiohttp.ClientSession() as client:
                async with client.get(f"http://127.0.0.1:{hub.config['api_port']}/v1/routes") as response:
                    self.assertEqual(response.status,200)
        finally:
            if hub.api_server:hub.api_server.close()
            await runner.cleanup()

    async def test_api_listener_repair_preserves_proxy_connection(self):
        hub = self.hub()
        app = web.Application()
        app.router.add_route('*','/{path:.*}',hub.api)
        runner = web.AppRunner(app)
        await runner.setup()
        hub.api_runner=runner
        hub.config['api_port']=0
        async def echo(reader,writer):
            try:
                while block:=await reader.read(100):
                    writer.write(block)
                    await writer.drain()
            finally:writer.close()
        proxy=await asyncio.start_server(echo,'127.0.0.1',0)
        reader,writer=await asyncio.open_connection('127.0.0.1',proxy.sockets[0].getsockname()[1])
        try:
            self.assertTrue(await hub.ensure_api_listener())
            port=hub.api_server.sockets[0].getsockname()[1]
            hub.config['api_port']=port
            self.assertFalse(await hub.ensure_api_listener())
            # WinError 64 closes the listening Server; emulate that observable state.
            hub.api_server.close()
            self.assertTrue(await hub.ensure_api_listener())
            import aiohttp
            async with aiohttp.ClientSession() as client:
                async with client.get(f'http://127.0.0.1:{port}/v1/routes') as response:
                    self.assertEqual(response.status,200)
            writer.write(b'still connected');await writer.drain()
            self.assertEqual(await reader.readexactly(15),b'still connected')
            hub.stop_event.set()
            hub.api_server.close()
            self.assertFalse(await hub.ensure_api_listener())
        finally:
            writer.close();await writer.wait_closed()
            proxy.close();await proxy.wait_closed()
            if hub.api_server:hub.api_server.close()
            await runner.cleanup()

    async def test_next_goes_round_robin_from_the_lowest_ping(self):
        # In turn, from the lowest ping to the highest, then from the start again.
        hub = self.hub(3)
        for provider, ping in zip(hub.providers.values(), (300, 100, 200)):
            provider.latency_ms = ping
        given = [(await hub.next_route({}))['id'] for _ in range(4)]
        self.assertEqual(given, ['opera-1', 'opera-2', 'opera-0', 'opera-1'])
        # Nothing is held: the same route goes to the next client in its turn.
        self.assertFalse(hasattr(hub, 'leases'))

    async def test_short_lived_services_go_first_in_each_round(self):
        # A provider whose routes do not live long is handed out first.
        items = [dict(id=name, service=name.split('-')[0], upstream=f'http://127.0.0.1:{21000 + n}',
                      discovery_exit_ip=f'8.8.8.{n + 1}')
                 for n, name in enumerate(('long-0', 'short-0', 'long-1'))]
        hub = VPNHub({'providers': items}, self.root)
        self.addAsyncCleanup(settle_check_save, hub)
        for provider, ping in zip(hub.providers.values(), (10, 300, 20)):
            provider.healthy, provider.exit_ip, provider.latency_ms = True, provider.config['discovery_exit_ip'], ping
        # Nothing seen yet: from the lowest ping, as before.
        self.assertEqual([(await hub.next_route({}))['id'] for _ in range(3)], ['long-0', 'long-1', 'short-0'])
        clock = [0.0]
        hub.lifetimes = Lifetimes(clock=lambda: clock[0])
        for service, seconds in (('short', 60), ('long', 86400)):
            for number in range(MIN_SAMPLES):
                hub.lifetimes.observe([{'id': f'gone-{service}-{number}', 'service': service, 'exit_ip': '9.9.9.9'}])
                clock[0] += seconds
                hub.lifetimes.observe([])
        given = [(await hub.next_route({}))['id'] for _ in range(4)]
        self.assertEqual(given, ['short-0', 'long-0', 'long-1', 'short-0'])
        # None of the short-lived left: the long-lived ones.
        self.assertEqual((await hub.next_route({'exclude': ['short']}))['id'], 'long-0')

    async def test_next_takes_each_services_median_once(self):
        # The median per route was half the time of ``next`` with 3,000 routes.
        hub = self.hub(4)
        asked = []
        median = hub.lifetimes.median
        hub.lifetimes.median = lambda service: asked.append(service) or median(service)
        await hub.next_route({})
        self.assertEqual(asked, ['opera'])

    def test_the_benchmark_of_the_hubs_loop_still_runs(self):
        # ci/bench_routes.py is how the numbers in the README are repeated.
        import subprocess
        import sys
        result = subprocess.run([sys.executable, '-X', 'utf8', '-B', str(ROOT / 'ci' / 'bench_routes.py'),
                                 '--routes', '30', '--repeat', '3'], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        for operation in ('next_route', 'stream refresh', 'save_checks'):
            self.assertIn(f'30 routes  {operation}', result.stdout)

    async def test_the_streams_comparison_measures_route_lives(self):
        hub = self.hub(1)
        clock = [0.0]
        hub.lifetimes = Lifetimes(clock=lambda: clock[0])
        hub.observed_routes()
        clock[0] += 90
        next(iter(hub.providers.values())).healthy = False
        hub.observed_routes()
        self.assertEqual(hub.status()['lifetimes'], {'opera': {'median_seconds': None, 'samples': 1}})
        self.assertIs(hub.route_stream.table.__func__, VPNHub.observed_routes)

    async def test_next_skips_excluded_routes_services_and_exit_ips(self):
        hub = self.hub(3)
        route = await hub.next_route({'exclude': ['opera-0', '8.8.8.2']})
        self.assertEqual(route['id'], 'opera-2')
        with self.assertRaises(VPNHubError) as caught:
            await hub.next_route({'exclude': ['opera']})
        self.assertEqual((caught.exception.code, caught.exception.status), ('no_healthy_provider', 503))
        with self.assertRaises(VPNHubError) as caught:
            await hub.next_route({'exclude': ['bad id!']})
        self.assertEqual(caught.exception.status, 400)

    async def test_next_gives_only_listed_routes(self):
        hub = self.hub(3)
        first, second, third = hub.providers.values()
        first.healthy = False
        second.config['auto_select'] = False   # an anchor or a duplicate exit (Opera)
        self.assertEqual({(await hub.next_route({}))['id'] for _ in range(3)}, {third.id})
        self.assertEqual([r['id'] for r in hub.routes()['routes']], [third.id])
        third.retired = True
        with self.assertRaises(VPNHubError):
            await hub.next_route({})

    async def test_route_view_has_a_password_free_proxy_url(self):
        hub = self.hub()
        route = await hub.next_route({'domains': ['www.fiverr.com']})
        self.assertEqual(route, {'id': 'opera-0', 'service': 'opera', 'exit_ip': '8.8.8.1',
                                 'latency_ms': None, 'ends_at': None,
                                 'proxy_url': 'http://opera-0@127.0.0.1:18888'})

    async def test_routes_are_ready_after_every_route_had_its_first_check(self):
        hub = self.hub(2)
        hub.started_at -= 60   # past the time the providers have to send their lists
        self.assertFalse(hub.routes()['ready'])
        for provider in hub.providers.values():
            provider.initialized = True
        self.assertTrue(hub.routes()['ready'])
        self.assertEqual(len(hub.routes()['routes']), 2)

    async def test_current_check_is_visible_and_overlapping_checks_do_not_clear_each_other(self):
        hub = self.hub()
        provider = next(iter(hub.providers.values()))
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]
        calls = []
        async def slow_probe(upstream):
            index = len(calls)
            calls.append(upstream)
            entered[index].set()
            await release[index].wait()
            return provider.exit_ip
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=slow_probe):
            first = asyncio.create_task(hub.check(provider))
            await entered[0].wait()
            self.assertTrue(hub.status()['providers'][0]['checking'])
            self.assertEqual(provider.checked_at, 0)
            second = asyncio.create_task(hub.check(provider))
            await entered[1].wait()
            release[0].set()
            await first
            snapshot = hub.status()['providers'][0]
            self.assertTrue(snapshot['checking'])
            self.assertIn('Проверка IP', snapshot['check_stage'])
            self.assertIsNotNone(snapshot['check_started_at'])
            release[1].set()
            await second
            self.assertFalse(hub.status()['providers'][0]['checking'])

    async def test_rotating_service_keeps_health_after_exit_change(self):
        """Psiphon gives a new egress on reconnection; pin_discovery_exit=false keeps
        the route healthy and only moves its generation (D-122)."""
        hub = self.hub()
        provider = next(iter(hub.providers.values()))
        provider.config['command'] = None
        hub.config['services'] = {'opera': {'pin_discovery_exit': False}}
        generation = provider.generation
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value='9.9.9.9')):
            await hub.check(provider)
        self.assertTrue(provider.healthy)
        self.assertEqual(provider.exit_ip, '9.9.9.9')
        self.assertEqual(provider.generation, generation + 1)
        self.assertEqual((await hub.next_route({}))['exit_ip'], '9.9.9.9')

    async def test_changed_exit_closes_the_route_connections(self):
        """Nobody holds a route (D-154): what was on the old exit ends with it, so no
        connection moves to another IP (D-122). The solver's grants end at the pinggy
        service, which follows the stream."""
        hub = self.hub()
        provider = next(iter(hub.providers.values()))
        hub.config['services'] = {'opera': {'pin_discovery_exit': False}}
        closed = []
        provider.writers.add(Writer(closed, 'route'))
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value='9.9.9.9')):
            await hub.check(provider)
        self.assertEqual(closed, ['route'])
        # The same exit again changes nothing.
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value='9.9.9.9')):
            await hub.check(provider)
        self.assertEqual(closed, ['route'])

    async def test_pinned_service_still_rejects_exit_change(self):
        """A service pinned to its first exit, the default, fails a route on another (D-122)."""
        hub = self.hub()
        provider = next(iter(hub.providers.values()))
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value='9.9.9.9')):
            await hub.check(provider)
        self.assertFalse(provider.healthy)
        self.assertEqual(provider.error, 'ConnectionError')
        self.assertEqual(hub.routes()['routes'], [])

    async def test_api_without_auth_and_shutdown(self):
        hub = self.hub()
        app = web.Application()
        app.router.add_route('*', '/{path:.*}', hub.api)
        async with TestClient(TestServer(app)) as client:
            self.assertEqual((await client.get('/v1/status')).status, 200)
            # Nothing is held, so nothing holds the stop.
            self.assertEqual((await client.post('/v1/shutdown')).status, 200)
            self.assertTrue(hub.stop_event.is_set())

    async def test_page_checks_are_not_the_route_providers(self):
        # Page checks left the route provider: asking for one is an error, not a silent no-op.
        hub = self.hub()
        app = web.Application()
        app.router.add_route('*', '/{path:.*}', hub.api)
        async with TestClient(TestServer(app)) as client:
            response = await client.post('/v1/checks', json={'provider': 'all', 'pages': True})
            self.assertEqual((response.status, (await response.json())['error']), (400, 'page_checks_not_here'))
            self.assertEqual(hub.check_jobs, {})
        self.assertNotIn('page_checks', hub.status()['providers'][0])

    async def test_private_destination_rejected(self):
        for host in ['127.0.0.1', '::1', '192.168.1.1']:
            with self.assertRaises(ValueError):
                await public_destination(host, 443)
        with self.assertRaises(ValueError):
            await public_destination('example.org', 443, ['api.ipify.org'])

    async def start_backend(self, hub):
        received = []
        async def upstream(reader, writer):
            received.append(await reader.readuntil(b'\r\n\r\n'))
            writer.write(b'HTTP/1.1 200 OK\r\n\r\n')
            await writer.drain()
            received.append(await reader.readuntil(b'\r\n\r\n'))
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nPASS')
            await writer.drain()
            writer.close()
        backend = await asyncio.start_server(upstream, '127.0.0.1', 0)
        self.addAsyncCleanup(backend.wait_closed)
        self.addCleanup(backend.close)
        next(iter(hub.providers.values())).config['upstream'] = f'http://127.0.0.1:{backend.sockets[0].getsockname()[1]}'
        return received

    async def ask(self, hub, user, *, host='example.org'):
        proxy = await asyncio.start_server(hub.proxy, '127.0.0.1', 0)
        try:
            reader, writer = await asyncio.open_connection('127.0.0.1', proxy.sockets[0].getsockname()[1])
            head = f'GET http://{host}/test HTTP/1.1\r\nHost: {host}\r\n'
            if user is not None:
                head += f"Proxy-Authorization: Basic {base64.b64encode(user.encode()).decode()}\r\n"
            with patch('request_gateway.route_provider.vpn_hub.proxy.public_destination',
                       new=AsyncMock(side_effect=public_destination_without_dns)):
                writer.write((head + '\r\n').encode())
                await writer.drain()
                response = await asyncio.wait_for(reader.read(), 3)
            writer.close()
            await writer.wait_closed()
            return response
        finally:
            proxy.close()
            await proxy.wait_closed()

    async def test_proxy_takes_the_route_id_without_a_password(self):
        hub = self.hub()
        received = await self.start_backend(hub)
        response = await self.ask(hub, 'opera-0:')
        self.assertTrue(response.endswith(b'PASS'))
        self.assertIn(b'CONNECT example.org:80', received[0])
        self.assertIn(b'GET /test HTTP/1.1', received[1])
        self.assertNotIn(b'Proxy-Authorization', received[1])
        self.assertEqual(hub.traffic['opera']['connections'], 1)

    async def test_proxy_refuses_unknown_and_unlisted_routes(self):
        hub = self.hub()
        self.assertIn(b'407', (await self.ask(hub, None)).split(b'\r\n')[0])
        self.assertIn(b'Basic realm="VPN Hub"', await self.ask(hub, 'missing:'))
        next(iter(hub.providers.values())).healthy = False
        self.assertIn(b'503', (await self.ask(hub, 'opera-0:')).split(b'\r\n')[0])

    async def test_client_needs_no_state_files_or_authorization_header(self):
        from request_gateway.route_provider.vpn_hub.client import VPNHubClient
        seen = []
        async def endpoint(request):
            seen.append(dict(request.headers))
            return web.json_response({'ready': True})
        app = web.Application()
        app.router.add_get('/v1/status', endpoint)
        async with TestServer(app) as server:
            with patch('pathlib.Path.read_text', side_effect=AssertionError('No credential files')):
                client = VPNHubClient(str(server.make_url('/')).rstrip('/'))
                self.assertEqual(await asyncio.to_thread(client.status), {'ready': True})
        self.assertFalse(list(self.root.glob('state/*.txt')))
        self.assertEqual(len(seen), 1)
        self.assertNotIn('Authorization', seen[0])

    async def test_api_gives_routes_without_credentials(self):
        hub = self.hub(2)
        self.assertFalse(list(hub.state.glob("*.txt")))
        app = web.Application()
        app.router.add_route('*', '/{path:.*}', hub.api)
        async with TestClient(TestServer(app)) as client:
            listed = await (await client.get('/v1/routes')).json()
            self.assertEqual([r['id'] for r in listed['routes']], ['opera-0', 'opera-1'])
            response = await client.post('/v1/routes/next', json={'exclude': ['opera-0']})
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())['id'], 'opera-1')
            self.assertEqual((await (await client.get('/v1/routes/opera-1')).json())['exit_ip'], '8.8.8.2')
            self.assertEqual((await client.get('/v1/routes/missing')).status, 404)
            response = await client.post('/v1/routes/next', json={'exclude': ['opera']})
            self.assertEqual((response.status, response.headers.get('Retry-After')), (503, '5'))
            self.assertEqual((await client.post('/v1/routes/next', json=[])).status, 400)
            # Grants are the pinggy service's.
            self.assertEqual((await client.delete('/v1/grants/missing')).status, 404)
            self.assertEqual((await client.post('/v1/grants', json={})).status, 404)
            for gone in ('/v1/lease-requests', '/v1/leases', '/v1/maintenance', '/v1/sessions', '/v1/inventory-jobs'):
                self.assertEqual((await client.get(gone)).status, 404)

    async def test_speed_jobs_preserve_proxy_health_when_speed_endpoint_fails(self):
        hub = self.hub()
        provider = next(iter(hub.providers.values()))
        job = {'done': 0, 'finished': False, 'error': None}
        with patch('request_gateway.route_provider.vpn_hub.health.observe_ip', new=AsyncMock(return_value=provider.exit_ip)), \
                patch('request_gateway.route_provider.vpn_hub.speed.bandwidth', return_value={'error': 'HTTPError', 'download_mbps': None}):
            await hub.check_selected(job, [provider], True, 2097152, 262144)
        self.assertTrue(provider.healthy)
        self.assertEqual(provider.speed['error'], 'HTTPError')
        self.assertTrue(job['finished'])
        self.assertEqual(job['done'], 1)


if __name__ == '__main__':
    unittest.main()
