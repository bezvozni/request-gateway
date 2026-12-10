"""Public route contract (D-131, D-154): ``next`` gives a route, its proxy URL carries
the bytes until the route stops being listed."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, ClientTimeout, web
from aiohttp.test_utils import TestServer

from request_gateway.route_provider.vpn_hub import server
from request_gateway.route_provider.vpn_hub.client import VPNHubClient
from request_gateway.route_provider.network import headers
from request_gateway.route_provider.vpn_hub.server import VPNHub

from tests.support.hub import settle_check_save


class DirectRouteTests(unittest.IsolatedAsyncioTestCase):
    """A client that needs only a route gets it from the route provider alone (D-131), and
    nothing is leased (D-154)."""

    async def test_next_route_carries_bytes_until_it_is_no_longer_listed(self):
        # Numeric destination avoids DNS. Only the fixture receives a TCP connection.
        target = '1.1.1.1'
        upstream_requests = []

        async def upstream(reader, writer):
            try:
                connect = await headers(reader)
                writer.write(b'HTTP/1.1 200 OK\r\n\r\n')
                await writer.drain()
                request = await headers(reader)
                upstream_requests.append((connect.splitlines()[0], request))
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nroute')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        with tempfile.TemporaryDirectory() as root:
            async with await asyncio.start_server(upstream, '127.0.0.1', 0) as origin:
                port = origin.sockets[0].getsockname()[1]
                hub = VPNHub({'providers': [{'id': 'fixture', 'upstream': f'http://127.0.0.1:{port}'}]}, root)
                provider = hub.providers['fixture']
                provider.healthy, provider.exit_ip = True, target
                app = web.Application()
                app.router.add_route('*', '/{path:.*}', hub.api)
                async with TestServer(app) as api, await asyncio.start_server(hub.proxy, '127.0.0.1', 0) as proxy:
                    hub.config['proxy_port'] = proxy.sockets[0].getsockname()[1]
                    client = VPNHubClient(str(api.make_url('/')))
                    route = await asyncio.to_thread(client.next, domains=[target])
                    self.assertEqual((route['id'], route['exit_ip']), ('fixture', target))
                    address = route['proxy_url']
                    self.assertTrue(address.startswith('http://fixture@'))
                    async with ClientSession(timeout=ClientTimeout(total=5)) as http:
                        async with http.get(f'http://{target}/receipt', proxy=address) as response:
                            self.assertEqual((response.status, await response.text()), (200, 'route'))
                        # A route that fails its check is no longer listed: its proxy refuses.
                        provider.healthy = False
                        self.assertIsNone(await asyncio.to_thread(client.route, 'fixture'))
                        async with http.get(f'http://{target}/receipt', proxy=address) as response:
                            self.assertEqual(response.status, 503)
                        unknown = address.replace('fixture@', 'nobody@')
                        async with http.get(f'http://{target}/receipt', proxy=unknown) as response:
                            self.assertEqual(response.status, 407)
                    await settle_check_save(hub)

        self.assertEqual(len(upstream_requests), 1)
        connect, request = upstream_requests[0]
        self.assertEqual(connect, b'CONNECT 1.1.1.1:80 HTTP/1.1')
        self.assertTrue(request.startswith(b'GET /receipt HTTP/1.1\r\n'))
        self.assertNotIn(b'proxy-authorization:', request.lower())

    async def test_a_host_client_reaches_the_route_on_the_published_proxy_port(self):
        # Docker publishes the proxy on another host port. A forwarder stands in for
        # that publishing; the client on the host uses the URL it is given and nothing else.
        target = '1.1.1.1'

        async def upstream(reader, writer):
            try:
                await headers(reader)
                writer.write(b'HTTP/1.1 200 OK\r\n\r\n')
                await writer.drain()
                await headers(reader)
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nroute')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async def pipe(reader, writer):
            try:
                while data := await reader.read(65536):
                    writer.write(data)
                    await writer.drain()
            finally:
                writer.close()

        with tempfile.TemporaryDirectory() as root:
            async with await asyncio.start_server(upstream, '127.0.0.1', 0) as origin:
                port = origin.sockets[0].getsockname()[1]
                hub = VPNHub({'providers': [{'id': 'fixture', 'upstream': f'http://127.0.0.1:{port}'}]}, root)
                provider = hub.providers['fixture']
                provider.healthy, provider.exit_ip = True, target
                app = web.Application()
                app.router.add_route('*', '/{path:.*}', hub.api)
                async with TestServer(app) as api, await asyncio.start_server(hub.proxy, '127.0.0.1', 0) as proxy:
                    inner = proxy.sockets[0].getsockname()[1]

                    async def publish(reader, writer):
                        to_reader, to_writer = await asyncio.open_connection('127.0.0.1', inner)
                        await asyncio.gather(pipe(reader, to_writer), pipe(to_reader, writer))

                    async with await asyncio.start_server(publish, '127.0.0.1', 0) as published:
                        outer = published.sockets[0].getsockname()[1]
                        # What VPN_HUB_PUBLISHED_PROXY_PORT sets (its own test is below).
                        hub.config['proxy_port'], hub.published_proxy_port = inner, outer
                        route = await asyncio.to_thread(VPNHubClient(str(api.make_url('/'))).next, domains=[target])
                        self.assertEqual(route['proxy_url'], f'http://fixture@127.0.0.1:{outer}')
                        async with ClientSession(timeout=ClientTimeout(total=5)) as http:
                            async with http.get(f'http://{target}/receipt', proxy=route['proxy_url']) as response:
                                self.assertEqual((response.status, await response.text()), (200, 'route'))
                    await settle_check_save(hub)

    def test_published_proxy_port_comes_from_the_environment_and_is_checked(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.dict('os.environ', {'VPN_HUB_PUBLISHED_PROXY_PORT': '28888'}):
                hub = VPNHub({'proxy_port': 18888, 'providers': []}, root)
            self.assertEqual(hub.published_proxy_port, 28888)
            for bad in ('0', '65536', 'x'):
                with self.subTest(bad=bad), patch.dict('os.environ', {'VPN_HUB_PUBLISHED_PROXY_PORT': bad}):
                    with self.assertRaises(ValueError):
                        VPNHub({'providers': []}, root)

    def test_capacity_deduplicates_shared_exits_and_reports_empty_services(self):
        def row(service, ip, *, healthy=True, listed=True):
            return dict(service=service, exit_ip=ip, healthy=healthy, listed=listed)

        snapshot = {'catalog': [{'id': 'empty'}], 'pushed': {'a': {}, 'b': {}, 'empty': {}},
                    'lifetimes': {'a': {'median_seconds': 90, 'samples': 4}},
                    'providers': [row('a', '1.1.1.1'), row('b', '1.1.1.1'),
                                  row('a', '8.8.8.8', listed=False),
                                  row('a', '9.9.9.9', healthy=False, listed=False), row('b', None)]}
        client = VPNHubClient()
        with patch.object(client, 'status', return_value=snapshot):
            report = client.capacity()
            self.assertEqual((report['healthy_unique_ips'], report['listed_unique_ips']), (2, 1))
            self.assertEqual(report['services']['empty']['configured_routes'], 0)
            self.assertEqual(report['services']['a']['healthy_unique_ips'], 2)
            # How long a service's routes live, without addresses.
            self.assertEqual(report['services']['a']['lifetime'], {'median_seconds': 90, 'samples': 4})
            self.assertIsNone(report['services']['b']['lifetime'])

    def test_capacity_tells_a_silent_provider_from_one_without_exits(self):
        # A catalogued provider no container sends for is unknown, not zero.
        # Tor's routes are here though it is not in ``pushed``: it sends all the same.
        snapshot = {'catalog': [], 'pushed': {'opera': {}, 'proton': {}},
                    'providers': [dict(service='opera', exit_ip='8.8.8.1', healthy=True, listed=True),
                                  dict(service='proton', exit_ip=None, healthy=False, listed=False),
                                  dict(service='tor', exit_ip='8.8.8.1', healthy=True, listed=True)]}
        package = [{'id': 'opera'}, {'id': 'proton'}, {'id': 'windscribe'}]
        client = VPNHubClient()
        with patch.object(client, 'status', return_value=snapshot), \
                patch('request_gateway.route_provider.vpn_hub.client.provider_catalog', return_value=package):
            report = client.capacity()
        services = report['services']
        self.assertEqual(sorted(services), ['opera', 'proton', 'tor', 'windscribe'])
        self.assertEqual(services['windscribe'], {'state': 'silent', 'configured_routes': None,
                                                  'healthy_unique_ips': None, 'listed_unique_ips': None,
                                                  'lifetime': None})
        self.assertEqual((services['proton']['state'], services['proton']['healthy_unique_ips']), ('sending', 0))
        self.assertEqual((services['tor']['state'], services['opera']['healthy_unique_ips']), ('sending', 1))
        self.assertEqual(report['healthy_unique_ips'], 1)       # one exit shared by two providers
        self.assertNotIn('8.8.8', json.dumps(report))

    def test_the_package_catalog_has_every_provider_folder(self):
        from request_gateway.route_provider.vpn_hub.client import provider_catalog
        providers = Path(server.__file__).parents[1] / 'providers'
        if not any(providers.glob('*/Dockerfile')):
            # tests/container/routes_smoke.py runs this file inside the routes image, which carries no
            # provider folders; their catalog is checked from a checkout.
            self.skipTest('no provider folders in this image')
        folders = {p.parent.name for p in providers.glob('*/provider.json')}
        self.assertTrue(folders)
        self.assertEqual({entry['id'] for entry in provider_catalog()}, folders)
