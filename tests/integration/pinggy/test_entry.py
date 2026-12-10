"""The solver's entry: grants, what they let through, and how they end."""
import asyncio
import base64
import json
import os
from pathlib import Path
import queue
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import urllib.error

from aiohttp import web
from aiohttp.test_utils import TestServer

from request_gateway.pinggy.client import PinggyClient
from request_gateway.pinggy.entry import EntryError, PinggyEntry

NO_TOKEN = {'PINGGY_TOKEN': '', 'PINGGY_TOKEN_FILE': ''}


async def public_destination_without_dns(host, port, allowed=()):
    """The destination rule without a DNS lookup: only the domain limits."""
    if allowed and not any(host == item or host.endswith('.' + item) for item in allowed):
        raise ValueError('denied_destination')


class Routes:
    """The route provider as the entry asks it when the stream is down."""
    def __init__(self):
        self.listed = {'route-1': dict(id='route-1', exit_ip='8.8.8.1', ends_at=None,
                                       proxy_url='http://route-1@127.0.0.1:18888')}
        self.asked = []

    def route(self, route_id):
        self.asked.append(route_id)
        value = self.listed.get(route_id)
        return None if value is None else dict(value)


class Streaming(Routes):
    """The route provider with its stream: the test puts the events."""
    def __init__(self):
        super().__init__()
        self.events = queue.Queue()

    def watch(self, stop=None, **kwargs):
        while not stop.is_set():
            try:
                yield self.events.get(timeout=0.05)
            except queue.Empty:
                continue


class Writer:
    """A connection's writer that notes its close."""
    def __init__(self, log, mark):
        self.log, self.mark = log, mark

    def close(self):
        self.log.append(self.mark)


def basic(user):
    return base64.b64encode(user.encode()).decode()


class EntryTests(unittest.IsolatedAsyncioTestCase):
    """The solver's entry runs on its own and lets in only by a grant (D-154, D-155)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.routes = Routes()

    def entry(self, ready=True):
        with patch.dict(os.environ, NO_TOKEN):
            entry = PinggyEntry({}, self.root, routes=self.routes)
        entry.tunnel = SimpleNamespace(ready=lambda: ready, host='test.pinggy.io', port=1234)
        return entry

    async def grant(self, entry, *domains, **extra):
        return await entry.grant(dict({'route': 'route-1', 'domains': list(domains or ['example.org'])}, **extra))

    @staticmethod
    def password(grant):
        return grant['external_proxy_url'].split('@')[0].rsplit(':', 1)[1]

    async def until(self, condition):
        for _ in range(150):
            if condition():
                return
            await asyncio.sleep(0.02)
        self.fail('condition not met')

    # --- grants -------------------------------------------------------------------------
    async def test_grant_needs_a_tunnel_a_listed_route_domains_and_a_time(self):
        with self.assertRaises(EntryError) as caught:
            await self.grant(self.entry(ready=False))
        self.assertEqual(caught.exception.code, 'external_bridge_unavailable')
        entry = self.entry()
        with self.assertRaises(EntryError) as caught:
            await entry.grant({'route': 'route-1'})
        self.assertEqual((caught.exception.code, caught.exception.status), ('invalid_domains', 400))
        with self.assertRaises(EntryError) as caught:
            await entry.grant({'route': 'missing', 'domains': ['example.org']})
        self.assertEqual((caught.exception.code, caught.exception.status), ('unknown_route', 404))
        with self.assertRaises(EntryError) as caught:
            await self.grant(entry, seconds=5)
        self.assertEqual(caught.exception.status, 400)
        before = time.time()
        grant = await self.grant(entry, 'www.fiverr.com', seconds=300)
        self.assertEqual((grant['route'], grant['exit_ip'], grant['domains']),
                         ('route-1', '8.8.8.1', ['www.fiverr.com']))
        self.assertGreaterEqual(grant['ends_at'], before + 300)
        self.assertLess(grant['ends_at'], before + 302)
        self.assertTrue(grant['external_proxy_url'].startswith(f"http://{grant['grant_id']}:"))
        self.assertTrue(grant['external_proxy_url'].endswith('@test.pinggy.io:1234'))
        self.assertTrue(entry.grants.revoke(grant['grant_id']))
        self.assertFalse(entry.grants.revoke(grant['grant_id']))
        # The route provider cannot answer: no grant, and nothing is guessed.
        self.routes.route = Mock(side_effect=OSError('fixture'))
        with self.assertRaises(EntryError) as caught:
            await self.grant(entry)
        self.assertEqual((caught.exception.code, caught.exception.status), ('routes_unavailable', 503))
        self.assertFalse(entry.grants)

    async def test_a_grant_ends_with_its_route_or_at_its_time(self):
        entry = self.entry()
        self.routes.listed['route-1']['ends_at'] = time.time() + 100
        grant = await self.grant(entry, seconds=600)
        self.assertLessEqual(grant['ends_at'], time.time() + 100)
        closed = []
        entry.grants[grant['grant_id']].writers.add(Writer(closed, True))
        entry.grants[grant['grant_id']].ends = time.time() - 1
        entry.grants.prune()
        self.assertFalse(entry.grants)
        self.assertEqual(closed, [True])

    async def test_a_route_gone_or_moved_ends_its_grants(self):
        entry = self.entry()
        listed = self.routes.listed['route-1']
        first = await self.grant(entry)
        closed = []
        entry.grants[first['grant_id']].writers.add(Writer(closed, 'first'))
        entry.route_event('changed', {'version': 2, 'route': dict(listed, exit_ip='9.9.9.9')})
        self.assertNotIn(first['grant_id'], entry.grants)
        self.assertEqual(closed, ['first'])
        # The same exit again changes nothing.
        second = await self.grant(entry)
        entry.route_event('changed', {'version': 3, 'route': dict(listed)})
        self.assertIn(second['grant_id'], entry.grants)
        entry.route_event('removed', {'version': 4, 'id': 'route-1'})
        self.assertFalse(entry.grants)
        # A new connection to the stream ends what went away while it was down.
        third = await self.grant(entry)
        entry.route_event('snapshot', {'version': 5, 'ready': True, 'routes': [dict(listed)]})
        self.assertIn(third['grant_id'], entry.grants)
        entry.route_event('snapshot', {'version': 6, 'ready': True, 'routes': []})
        self.assertFalse(entry.grants)

    async def test_the_stream_answers_while_it_is_up_and_the_provider_after(self):
        self.routes = Streaming()
        entry = self.entry()
        entry.follow_routes()
        self.addCleanup(entry.follower.close)
        self.routes.events.put(('snapshot', {'version': 1, 'ready': True,
                                             'routes': [dict(self.routes.listed['route-1'])]}))
        await self.until(lambda: entry.follower.table() is not None)
        await self.grant(entry)
        self.assertEqual(self.routes.asked, [])
        self.assertTrue(entry.status()['routes_followed'])
        self.routes.events.put(('removed', {'version': 2, 'id': 'route-1'}))
        await self.until(lambda: not entry.grants)
        with self.assertRaises(EntryError) as caught:
            await self.grant(entry)
        self.assertEqual(caught.exception.code, 'unknown_route')
        self.routes.events.put(('lost', {'error': 'fixture'}))
        await self.until(lambda: entry.follower.table() is None)
        self.assertFalse(entry.status()['routes_followed'])
        await self.grant(entry)
        self.assertEqual(self.routes.asked, ['route-1'])

    # --- the entry ----------------------------------------------------------------------
    async def start_route_proxy(self, answer=b'HTTP/1.1 200 OK\r\n\r\n'):
        """The route's proxy at the route provider: notes what the entry sends it."""
        received = []

        async def proxy(reader, writer):
            head = await reader.readuntil(b'\r\n\r\n')
            received.append(head)
            if head.startswith(b'CONNECT'):
                writer.write(answer)
                await writer.drain()
                if answer.startswith(b'HTTP/1.1 200'):
                    received.append(await reader.readexactly(4))
                    writer.write(b'pong')
                    await writer.drain()
            else:
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nPASS')
                await writer.drain()
            writer.close()
        server = await asyncio.start_server(proxy, '127.0.0.1', 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        self.routes.listed['route-1']['proxy_url'] = f'http://route-1@127.0.0.1:{port}'
        return received

    async def ask(self, entry, user, *, host='example.org', connect=False):
        """One connection of the solver's browser through the entry."""
        server = await asyncio.start_server(entry.entry, '127.0.0.1', 0)
        try:
            reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
            if connect:
                head = f'CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n'
            else:
                head = f'GET http://{host}/test HTTP/1.1\r\nHost: {host}\r\n'
            if user is not None:
                head += f'Proxy-Authorization: Basic {basic(user)}\r\n'
            with patch('request_gateway.pinggy.proxy.public_destination',
                       new=AsyncMock(side_effect=public_destination_without_dns)):
                writer.write((head + '\r\n').encode())
                await writer.drain()
                if connect:
                    response = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 3)
                    if response.startswith(b'HTTP/1.1 200'):
                        writer.write(b'ping')
                        await writer.drain()
                    response += await asyncio.wait_for(reader.read(), 3)
                else:
                    response = await asyncio.wait_for(reader.read(), 3)
            writer.close()
            await writer.wait_closed()
            return response
        finally:
            server.close()
            await server.wait_closed()

    async def test_the_entry_lets_in_only_a_grant_for_its_domains_and_goes_to_the_route(self):
        received = await self.start_route_proxy()
        entry = self.entry()
        # The route id alone opens nothing from the internet; the realm is protocol.
        response = await self.ask(entry, 'route-1:')
        self.assertIn(b'407', response.split(b'\r\n')[0])
        self.assertIn(b'Basic realm="VPN Hub"', response)
        self.assertIn(b'407', (await self.ask(entry, None)).split(b'\r\n')[0])
        grant = await self.grant(entry)
        user = f"{grant['grant_id']}:{self.password(grant)}"
        self.assertIn(b'407', (await self.ask(entry, f"{grant['grant_id']}:wrong")).split(b'\r\n')[0])
        refused = await self.ask(entry, user, host='other.org')
        self.assertIn(b'403', refused.split(b'\r\n')[0])
        self.assertEqual(entry.grants[grant['grant_id']].refused, {'other.org:80': 1})
        self.assertEqual(received, [])
        response = await self.ask(entry, user)
        self.assertTrue(response.endswith(b'PASS'))
        # The route's proxy gets the route id as its user name, never the grant's password.
        self.assertTrue(received[0].startswith(b'GET http://example.org/test HTTP/1.1\r\n'))
        self.assertIn(f"Proxy-Authorization: Basic {basic('route-1:')}".encode(), received[0])
        self.assertEqual(received[0].count(b'Proxy-Authorization'), 1)
        tunneled = await self.ask(entry, user, connect=True)
        self.assertTrue(tunneled.startswith(b'HTTP/1.1 200'))
        self.assertTrue(tunneled.endswith(b'pong'))
        self.assertTrue(received[1].startswith(b'CONNECT example.org:443 HTTP/1.1\r\n'))
        self.assertIn(f"Proxy-Authorization: Basic {basic('route-1:')}".encode(), received[1])
        self.assertEqual(received[2], b'ping')
        self.assertNotIn(self.password(grant).encode(), b''.join(received))
        self.assertEqual(entry.traffic['example.org']['connections'], 2)
        entry.grants.revoke(grant['grant_id'])
        # Which destinations were refused: host and port only.
        logged = (self.root / 'refused-destinations.jsonl').read_text(encoding='utf-8')
        self.assertIn('other.org:80', logged)
        self.assertNotIn(self.password(grant), logged)
        self.assertIn(b'407', (await self.ask(entry, user)).split(b'\r\n')[0])

    async def test_a_route_moved_since_the_grant_ends_it_at_the_next_connection(self):
        received = await self.start_route_proxy()
        entry = self.entry()
        grant = await self.grant(entry)
        self.routes.listed['route-1']['exit_ip'] = '9.9.9.9'
        response = await self.ask(entry, f"{grant['grant_id']}:{self.password(grant)}")
        self.assertIn(b'503', response.split(b'\r\n')[0])
        self.assertFalse(entry.grants)
        self.assertEqual(received, [])

    async def test_the_route_provider_refusing_the_route_is_a_503(self):
        received = await self.start_route_proxy(
            answer=b'HTTP/1.1 407 Proxy Error\r\nProxy-Authenticate: Basic realm="VPN Hub"\r\n\r\n')
        entry = self.entry()
        grant = await self.grant(entry)
        response = await self.ask(entry, f"{grant['grant_id']}:{self.password(grant)}", connect=True)
        self.assertIn(b'503', response.split(b'\r\n')[0])
        self.assertNotIn(b'realm', response)
        self.assertEqual(len(received), 1)

    # --- API ----------------------------------------------------------------------------
    async def test_api_and_client(self):
        entry = self.entry()
        app = web.Application()
        app.router.add_route('*', '/{path:.*}', entry.api)
        async with TestServer(app) as server:
            client = PinggyClient(str(server.make_url('')).rstrip('/'))
            grant = await asyncio.to_thread(client.grant, 'route-1', ['example.org'], 120)
            self.assertEqual((grant['route'], grant['exit_ip']), ('route-1', '8.8.8.1'))
            status = await asyncio.to_thread(client.status)
            self.assertEqual((status['grants'], status['external_ready']), (1, True))
            self.assertNotIn(self.password(grant), json.dumps(status))
            self.assertEqual(await asyncio.to_thread(client.revoke, grant['grant_id']), {'revoked': True})
            self.assertEqual(await asyncio.to_thread(client.revoke, grant['grant_id']), {'revoked': False})
            for route_id, code, error in (('missing', 404, 'unknown_route'),):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    await asyncio.to_thread(client.grant, route_id, ['example.org'])
                with caught.exception as answer:
                    self.assertEqual((answer.code, json.loads(answer.read())['error']), (code, error))
            entry.tunnel = SimpleNamespace(ready=lambda: False, host='test.pinggy.io', port=1234)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                await asyncio.to_thread(client.grant, 'route-1', ['example.org'])
            with caught.exception as answer:
                self.assertEqual((answer.code, answer.headers['Retry-After']), (503, '5'))
                self.assertEqual(json.loads(answer.read())['error'], 'external_bridge_unavailable')
            # No token: the entry stays closed, and nothing is started.
            with self.assertRaises(urllib.error.HTTPError) as caught:
                await asyncio.to_thread(client.call, 'POST', '/v1/external/restart', {})
            with caught.exception as answer:
                self.assertEqual((answer.code, json.loads(answer.read())['error']), (400, 'pinggy_token_missing'))
            with self.assertRaises(urllib.error.HTTPError) as caught:
                await asyncio.to_thread(client.call, 'GET', '/v1/routes')
            with caught.exception as answer:
                self.assertEqual(answer.code, 404)


if __name__ == '__main__':
    unittest.main()
