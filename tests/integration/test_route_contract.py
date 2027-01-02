"""The gateway and the solver's entry on the route provider's real client, over HTTP (D-157).

The provider is ``tests/support/routes.py``, written from its CONTRACT.md. Checked here is
what this repository builds on that contract: a route is taken and used, a session and a
grant end when their route moves or goes, and nothing that changed while the stream was
down is missed after it comes back.

D-159: preserve the public dependency boundary and isolated deploy/rollback coverage.
"""
import asyncio
import base64
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout
from route_provider_client import VPNHubClient

from problem_solvers.pinggy.entry import PinggyEntry
from problem_solvers.pinggy.errors import EntryError
from request_gateway.session_manager.service import ROUTES_SECONDS

from tests.integration.session_manager.test_sessions import World, service_for
from tests.support.routes import StubRoutes

EXITS = {'stub-1': '8.8.8.1', 'stub-2': '8.8.8.2', 'stub-3': '8.8.8.3'}


async def until(condition, seconds=10):
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError('condition not met')


class RouteContractCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stub = await StubRoutes(EXITS).up()
        self.addAsyncCleanup(self.stub.down)
        self.client = VPNHubClient(self.stub.url)


class GatewayOnTheContractTests(RouteContractCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world = World()
        self.service = service_for(self.world, hub=self.client)
        self.addAsyncCleanup(self.service.close_all)

    def exits_in_use(self):
        return {handle.route['exit_ip'] for handle in self.world.made if not handle.closed}

    async def three_sessions(self):
        for _ in range(3):
            await self.service.create('freelancehunt')
        self.assertEqual(self.exits_in_use(), set(EXITS.values()))
        await self.service.reap()                    # the first reap starts the stream
        await until(lambda: self.service.watch.follower.table() is not None)

    async def test_sessions_take_routes_on_different_exits_and_a_route_carries_a_request(self):
        await self.three_sessions()
        route = self.world.made[0].route
        async with ClientSession(timeout=ClientTimeout(total=5)) as http:
            async with http.get('http://site.example/page', proxy=route['proxy_url']) as answer:
                self.assertEqual((answer.status, await answer.text()), (200, route['exit_ip']))
        self.assertEqual(self.stub.passed, [(route['id'], 'GET http://site.example/page HTTP/1.1')])
        self.assertTrue(all(body['domains'] for body in self.stub.asked))

    async def test_what_a_client_excludes_is_not_given_and_nothing_left_is_a_503(self):
        # D-118
        given = await asyncio.to_thread(self.client.next, exclude=('stub-1', '8.8.8.2'))
        self.assertEqual(given['id'], 'stub-3')
        with self.assertRaises(urllib.error.HTTPError) as caught:
            await asyncio.to_thread(self.client.next, exclude=('stub',))
        with caught.exception as error:
            self.assertEqual((error.code, error.headers['Retry-After']), (503, '5'))
        self.assertIsNone(await asyncio.to_thread(self.client.route, 'gone'))

    async def test_a_moved_and_a_removed_route_close_their_sessions(self):
        await self.three_sessions()
        self.stub.move('stub-1', '8.8.8.9')
        self.stub.remove('stub-2')
        await until(lambda: 'stub-2' not in self.service.watch.follower.table()[1])
        self.assertEqual(await self.service.reap(), 2)
        self.assertEqual(self.exits_in_use(), {'8.8.8.3'})

    async def test_a_change_missed_while_the_provider_was_down_is_seen_after_it(self):
        await self.three_sessions()
        await self.stub.down()
        await until(lambda: self.service.watch.follower.table() is None)
        self.world.now += ROUTES_SECONDS
        # The provider answers nothing: that says nothing about the routes.
        self.assertEqual(await self.service.reap(), 0)
        self.stub.exits = {'stub-1': '8.8.8.1', 'stub-2': '8.8.8.99'}
        await self.stub.up()
        await until(lambda: self.service.watch.follower.table() is not None)
        self.assertEqual(await self.service.reap(), 2)
        self.assertEqual(self.exits_in_use(), {'8.8.8.1'})


class EntryOnTheContractTests(RouteContractCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.entry = PinggyEntry({}, Path(temp.name), routes=self.client)
        self.entry.tunnel = SimpleNamespace(host='bridge.example', port=1234, ready=lambda: True)
        self.entry.follow_routes()
        self.addCleanup(self.entry.follower.close)
        await until(self.followed)

    def followed(self):
        return self.entry.follower.table() is not None

    async def grant(self, route_id):
        return await self.entry.grant({'route': route_id, 'domains': ['site.example'], 'seconds': 60})

    async def ask(self, grant, host, address='1.1.1.1'):
        """One request of the solver's browser through the entry; ``host`` resolves to ``address``."""
        address_info = [(2, 1, 6, '', (address, 80))]
        server = await asyncio.start_server(self.entry.entry, '127.0.0.1', 0)
        async with server:
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname()[:2])
            url = urlsplit(grant['external_proxy_url'])
            token = base64.b64encode(f'{url.username}:{url.password}'.encode()).decode()
            with patch.object(asyncio.get_running_loop(), 'getaddrinfo', new=AsyncMock(return_value=address_info)):
                writer.write(f'GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n'
                             f'Proxy-Authorization: Basic {token}\r\n\r\n'.encode())
                answer = (await asyncio.wait_for(reader.read(), 10)).decode()
            writer.close()
            await writer.wait_closed()
        return int(answer.split()[1]), answer.rpartition('\r\n\r\n')[2]

    async def test_a_grant_reaches_its_route_and_only_public_addresses_of_its_domains(self):
        grant = await self.grant('stub-1')
        self.assertEqual(await self.ask(grant, 'site.example'), (200, '8.8.8.1'))
        # The check is the entry's own, before the provider sees anything.
        for host, address in (('other.example', '1.1.1.1'), ('evilsite.example', '1.1.1.1'),
                              ('site.example', '127.0.0.1'), ('site.example', '192.168.1.1'),
                              ('site.example', '169.254.169.254')):
            with self.subTest(host=host, address=address):
                self.assertEqual((await self.ask(grant, host, address))[0], 403)
        self.assertEqual(len(self.stub.passed), 1)

    async def test_a_moved_and_a_removed_route_end_their_grants(self):
        kept = await self.grant('stub-3')
        await self.grant('stub-1')
        await self.grant('stub-2')
        self.stub.move('stub-1', '8.8.8.9')
        self.stub.remove('stub-2')
        await until(lambda: set(self.entry.grants) == {kept['grant_id']})
        with self.assertRaisesRegex(EntryError, 'unknown_route'):
            await self.grant('stub-2')

    async def test_a_route_that_moved_while_the_provider_was_down_ends_its_grant(self):
        kept = await self.grant('stub-1')
        moved = await self.grant('stub-2')
        await self.stub.down()
        await until(lambda: not self.followed())
        with self.assertRaisesRegex(EntryError, 'routes_unavailable'):
            await self.grant('stub-3')
        self.stub.exits['stub-2'] = '8.8.8.99'
        await self.stub.up()
        await until(self.followed)
        await until(lambda: moved['grant_id'] not in self.entry.grants)
        self.assertEqual(set(self.entry.grants), {kept['grant_id']})


if __name__ == '__main__':
    unittest.main()
