"""The route provider's choice of source (D-124, D-153, D-155): Tor's routes come from
provider ``tor`` like any other provider's."""
import asyncio
import base64
import contextlib
import io
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, ClientTimeout
from aiohttp.test_utils import TestServer

from request_gateway.route_provider.sources import SOURCES, serves, source_of, source_order
from request_gateway.route_provider.vpn_hub.client import VPNHubClient
from request_gateway.route_provider.network import headers
from request_gateway.route_provider.vpn_hub.server import VPNHub, VPNHubError

from tests.support.hub import settle_check_save

TRENDS = ['trends.google.com', 'google.com']
VPN_EXIT = '1.1.1.1'


def _state_dir():
    return tempfile.TemporaryDirectory()


def tor_route(address, port=9, ends_in=1500):
    user = 'u' + address.replace('.', '')
    return {'id': 'tor-' + address.replace('.', '-'), 'upstream': f'http://{user}:p@127.0.0.1:{port}',
            'exit_ip': address, 'ends_at': time.time() + ends_in}


class ChoiceTests(unittest.TestCase):
    """The route provider chooses the source (D-153): Google goes to Tor first (D-124), and no
    other destination does (D-121)."""

    def test_google_goes_to_tor_first_and_everything_else_to_vpn(self):
        self.assertEqual(source_order(('trends.google.com', 'google.com')), ('tor', 'vpn'))
        self.assertEqual(source_order(('fiverr.com', 'fiverr-res.cloudinary.com')), ('vpn',))
        # A route serves all its domains: one that does not suit Tor keeps it on VPN.
        self.assertEqual(source_order(('google.com', 'youtube.com')), ('vpn',))
        self.assertEqual(source_order(('notgoogle.com',)), ('vpn',))
        self.assertEqual(source_order(()), ('vpn',))

    def test_tor_is_the_source_of_provider_tor_only(self):
        self.assertEqual(SOURCES, {'tor': ('tor',)})

    def test_a_route_serves_the_destinations_its_source_is_chosen_for(self):
        # A new route is checked on the sites it serves.
        tor, vpn = {'id': 'tor-1', 'service': 'tor'}, {'id': 'opera-1', 'service': 'opera'}
        self.assertEqual((source_of(tor), source_of(vpn)), ('tor', 'vpn'))
        self.assertTrue(serves(tor, TRENDS))
        self.assertTrue(serves(vpn, TRENDS))           # VPN takes Google over when Tor has none
        self.assertFalse(serves(tor, ('fiverr.com',)))
        self.assertTrue(serves(vpn, ('fiverr.com',)))


class RouteProviderTests(unittest.IsolatedAsyncioTestCase):
    """One route provider gives Tor and VPN routes by one set of rules (D-124, D-153), and
    passes over what a client excludes (D-118)."""

    def hub(self, root, *tor):
        """A route provider with one VPN route and Tor's routes as provider ``tor`` sent them."""
        hub = VPNHub({'providers': [{'id': 'fixture', 'service': 'psiphon', 'upstream': 'http://127.0.0.1:9'}]},
                     root, sources=SOURCES, source_order=source_order)
        hub.providers['fixture'].healthy, hub.providers['fixture'].exit_ip = True, VPN_EXIT
        with patch.object(hub, 'watch_route'), contextlib.redirect_stdout(io.StringIO()):
            hub.apply_pushed_routes('tor', [*tor])
        for item in tor:
            provider = hub.providers[item['id']]
            provider.healthy, provider.exit_ip, provider.initialized = True, item['exit_ip'], True
        self.addAsyncCleanup(settle_check_save, hub)
        return hub

    async def test_google_gets_a_tor_route_with_its_end_and_everything_else_a_vpn_one(self):
        with _state_dir() as root:
            sent = tor_route('198.51.100.10')
            hub = self.hub(root, sent)
            tor = await hub.next_route({'domains': TRENDS})
            fiverr = await hub.next_route({'domains': ['fiverr.com']})
            nothing = await hub.next_route({})
        self.assertEqual((tor['service'], tor['id'], tor['exit_ip']), ('tor', 'tor-198-51-100-10', '198.51.100.10'))
        # Tor changes the circuit after MaxCircuitDirtiness: its route has an end of its own.
        self.assertEqual(tor['ends_at'], sent['ends_at'])
        self.assertIn('@127.0.0.1:', tor['proxy_url'])   # the route provider's own proxy
        self.assertEqual((fiverr['id'], fiverr['ends_at'], nothing['id']), ('fixture', None, 'fixture'))

    async def test_when_tor_has_no_route_the_same_request_goes_to_vpn(self):
        with _state_dir() as root:
            hub = self.hub(root)
            self.assertEqual((await hub.next_route({'domains': TRENDS}))['id'], 'fixture')
            # A client that names Tor gets Tor's answer, and may retry it.
            with self.assertRaises(VPNHubError) as caught:
                await hub.next_route({'source': 'tor', 'domains': ['example.org']})
        self.assertEqual((caught.exception.code, caught.exception.status), ('no_healthy_provider', 503))

    async def test_tor_routes_go_round_by_ping_and_an_excluded_exit_is_passed_over(self):
        with _state_dir() as root:
            hub = self.hub(root, tor_route('198.51.100.10'), tor_route('198.51.100.20'))
            hub.providers['tor-198-51-100-10'].latency_ms = 300
            hub.providers['tor-198-51-100-20'].latency_ms = 900
            given = [(await hub.next_route({'domains': TRENDS}))['id'] for _ in range(3)]
            other = await hub.next_route({'domains': TRENDS, 'exclude': ['198.51.100.10']})
            # Excluding every Tor route leaves the request to VPN.
            vpn = await hub.next_route({'domains': TRENDS, 'exclude': ['tor-198-51-100-10', '198.51.100.20']})
        self.assertEqual(given, ['tor-198-51-100-10', 'tor-198-51-100-20', 'tor-198-51-100-10'])
        self.assertEqual((other['id'], vpn['id']), ('tor-198-51-100-20', 'fixture'))

    async def test_a_vpn_request_never_gets_a_tor_route(self):
        """A request for a site other than Google, or for source 'vpn', gets no Tor route, even
        when Tor has one and VPN has none (D-121)."""
        with _state_dir() as root:
            hub = self.hub(root, tor_route('198.51.100.10'))
            hub.providers['fixture'].healthy = False
            with self.assertRaises(VPNHubError):
                await hub.next_route({'domains': ['fiverr.com']})
            with self.assertRaises(VPNHubError):
                await hub.next_route({'source': 'vpn'})

    async def test_an_ended_tor_route_is_no_longer_listed(self):
        with _state_dir() as root:
            hub = self.hub(root, tor_route('198.51.100.10'))
            hub.providers['tor-198-51-100-10'].ends = time.time() - 1
            self.assertNotIn('tor-198-51-100-10', [route['id'] for route in hub.routes()['routes']])
            self.assertIsNone(hub.route('tor-198-51-100-10'))

    def test_the_choice_skips_tor_only_when_excluded_by_name(self):
        with _state_dir() as root:
            hub = VPNHub({'providers': []}, root, sources=SOURCES, source_order=source_order)
            choose = lambda **extra: hub.route_sources(hub.route_parameters({'domains': TRENDS, **extra}))
            self.assertEqual(choose(), ('tor', 'vpn'))
            # A solver's grant is the pinggy service's: ``external`` is ignored.
            self.assertEqual(choose(external=True), ('tor', 'vpn'))
            self.assertEqual(choose(exclude=['tor']), ('vpn',))
            self.assertEqual(choose(source='tor'), ('tor',))
            self.assertEqual(choose(source='vpn'), ('vpn',))
            with self.assertRaises(VPNHubError):
                choose(source='nowhere')
            # Without the Tor source the same request is a VPN one.
            hub.sources.clear()
            self.assertEqual(choose(), ('vpn',))

    async def test_a_tor_route_carries_bytes_on_its_own_circuit_through_the_shared_proxy(self):
        target = '1.1.1.1'
        seen = []

        async def tor_tunnel(reader, writer):
            # Tor's HTTPTunnelPort: the Proxy-Authorization user name picks the circuit.
            try:
                connect = await headers(reader)
                for line in connect.split(b'\r\n'):
                    if line.lower().startswith(b'proxy-authorization: basic '):
                        seen.append(base64.b64decode(line.split()[-1]).decode().split(':')[0])
                writer.write(b'HTTP/1.1 200 OK\r\n\r\n')
                await writer.drain()
                await headers(reader)
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\ntor')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        with _state_dir() as root:
            async with await asyncio.start_server(tor_tunnel, '127.0.0.1', 0) as tunnel:
                sent = tor_route('198.51.100.10', port=tunnel.sockets[0].getsockname()[1])
                hub = self.hub(root, sent)
                async with TestServer(hub.api_app()) as api, await asyncio.start_server(hub.proxy, '127.0.0.1', 0) as proxy:
                    hub.config['proxy_port'] = proxy.sockets[0].getsockname()[1]
                    client = VPNHubClient(str(api.make_url('/')))
                    route = await asyncio.to_thread(client.next, source='tor', domains=[target])
                    async with ClientSession(timeout=ClientTimeout(total=5)) as http:
                        async with http.get(f'http://{target}/', proxy=route['proxy_url']) as response:
                            self.assertEqual((response.status, await response.text()), (200, 'tor'))
                        # Past its end the route is gone: its proxy no longer knows it.
                        hub.providers[route['id']].ends = time.time() - 1
                        async with http.get(f'http://{target}/', proxy=route['proxy_url']) as response:
                            self.assertEqual(response.status, 407)
        self.assertEqual(route['service'], 'tor')
        self.assertEqual(seen, [sent['upstream'].split('//')[1].split(':')[0]])


if __name__ == '__main__':
    unittest.main()
