"""The route table as a stream: snapshot, changes, heartbeat, slow clients, the SDK."""
import asyncio
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from request_gateway.route_provider.vpn_hub.client import VPNHubClient
from request_gateway.route_provider.vpn_hub.route_stream import RouteStream, StreamClosed
from request_gateway.route_provider.vpn_hub.server import VPNHub

from tests.support.hub import settle_check_save


def route(route_id, address, ping=10):
    return {'id': route_id, 'service': 'opera', 'exit_ip': address, 'latency_ms': ping,
            'ends_at': None, 'proxy_url': f'http://{route_id}@127.0.0.1:18888'}


class Table:
    """A route table the test edits by hand."""

    def __init__(self):
        self.ready, self.routes = False, {}

    def __call__(self):
        return {'ready': self.ready, 'routes': list(self.routes.values())}


async def read_event(content):
    """The next Server-Sent Event of a response body: (name, data), or ('comment', text)."""
    kind, data = None, []
    while True:
        line = (await asyncio.wait_for(content.readline(), 5)).decode().rstrip('\r\n')
        if not line:
            if data:
                return kind, json.loads('\n'.join(data))
            if kind == 'comment':
                return kind, None
            continue
        if line.startswith(':'):
            kind = 'comment'
        elif line.startswith('event: '):
            kind = line[7:]
        elif line.startswith('data: '):
            data.append(line[6:])


class RouteStreamTests(unittest.IsolatedAsyncioTestCase):
    """The route list as a stream: a snapshot, then each change (D-155)."""

    async def test_changes_come_one_route_each_with_the_next_version(self):
        table = Table()
        stream = RouteStream(table)
        table.routes = {'a': route('a', '1.1.1.1'), 'b': route('b', '2.2.2.2')}
        watcher = stream.subscribe()
        self.assertEqual(watcher.snapshot, {'version': 2, 'ready': False, 'routes': list(table.routes.values())})
        table.routes['a'] = route('a', '1.1.1.9')                    # a new exit IP
        table.routes['b'] = route('b', '2.2.2.2', ping=40)           # a new ping
        table.routes['c'] = route('c', '3.3.3.3')
        del table.routes['a']
        table.ready = True
        self.assertEqual(stream.refresh(), [('removed', {'id': 'a'}),
                                            ('changed', {'route': route('b', '2.2.2.2', ping=40)}),
                                            ('added', {'route': route('c', '3.3.3.3')}),
                                            ('ready', {'ready': True})])
        sent = [await watcher.next(1) for _ in range(4)]
        self.assertEqual([json.loads(item.split(b'data: ')[1])['version'] for item in sent], [3, 4, 5, 6])
        self.assertTrue(sent[0].startswith(b'event: removed\n'))
        # Nothing changed: nothing is sent, the version stays.
        self.assertEqual(stream.refresh(), [])
        self.assertIsNone(await watcher.next(0.01))
        self.assertEqual(stream.version, 6)

    async def test_a_client_that_falls_behind_is_dropped_and_others_are_not(self):
        table = Table()
        stream = RouteStream(table, queue_limit=2)
        slow, quick = stream.subscribe(), stream.subscribe()
        for n in range(3):
            table.routes[str(n)] = route(str(n), f'1.1.1.{n}')
            stream.refresh()
            await quick.next(1)
        with self.assertRaises(StreamClosed):
            await slow.next(1)
        self.assertEqual(slow.ended, 'behind')
        self.assertIsNone(quick.ended)

    async def test_closing_ends_every_stream_and_refuses_new_ones(self):
        stream = RouteStream(Table())
        watcher = stream.subscribe()
        waiting = asyncio.create_task(watcher.next(30))
        await asyncio.sleep(0)
        stream.close()
        with self.assertRaises(StreamClosed):
            await asyncio.wait_for(waiting, 1)
        with self.assertRaises(StreamClosed):
            stream.subscribe()

    async def test_a_poke_compares_the_table_before_the_tick(self):
        table, stop = Table(), asyncio.Event()
        stream = RouteStream(table)
        watcher = stream.subscribe()
        runner = asyncio.create_task(stream.run(stop, tick=30))
        table.routes['a'] = route('a', '1.1.1.1')
        stream.poke()
        self.assertTrue((await watcher.next(1)).startswith(b'event: added\n'))
        stop.set()
        stream.poke()
        await asyncio.wait_for(runner, 1)


class HubStreamTests(unittest.IsolatedAsyncioTestCase):
    """The Hub streams its own route list over HTTP (D-155)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def hub(self, count=2):
        items = [dict(id=f'opera-{i}', service='opera', pool='opera-pool',
                      upstream=f'http://127.0.0.1:{21000 + i}') for i in range(count)]
        hub = VPNHub({'providers': items}, Path(self.temp.name))
        for n, provider in enumerate(hub.providers.values()):
            provider.healthy, provider.exit_ip, provider.latency_ms = True, f'8.8.8.{n + 1}', 100 + n
        self.addAsyncCleanup(settle_check_save, hub)
        return hub

    @staticmethod
    def app(hub, heartbeat=None):
        app = web.Application()
        if heartbeat is not None:
            async def watch(request):
                return await hub.route_stream.serve(request, heartbeat)
            app.router.add_get('/v1/routes/watch', watch)
        app.router.add_route('*', '/{path:.*}', hub.api)
        return app

    async def test_the_stream_starts_with_the_table_and_follows_a_removed_route(self):
        hub = self.hub()
        async with TestClient(TestServer(self.app(hub))) as client:
            listed = await (await client.get('/v1/routes')).json()
            response = await client.get('/v1/routes/watch')
            self.assertEqual(response.headers['Content-Type'], 'text/event-stream')
            kind, snapshot = await read_event(response.content)
            self.assertEqual(kind, 'snapshot')
            self.assertEqual((snapshot['ready'], snapshot['routes']), (listed['ready'], listed['routes']))
            # A route whose transport changed is gone from the table at once.
            first = hub.providers['opera-0']
            first.healthy = False
            hub.changed(first)
            hub.route_stream.refresh()
            self.assertEqual(await read_event(response.content),
                             ('removed', {'version': snapshot['version'] + 1, 'id': 'opera-0'}))
            self.assertEqual([r['id'] for r in (await (await client.get('/v1/routes')).json())['routes']],
                             ['opera-1'])
            hub.route_stream.close()

    async def test_a_quiet_stream_sends_heartbeats(self):
        hub = self.hub()
        async with TestClient(TestServer(self.app(hub, heartbeat=0.05))) as client:
            response = await client.get('/v1/routes/watch')
            self.assertEqual((await read_event(response.content))[0], 'snapshot')
            self.assertEqual(await read_event(response.content), ('comment', None))
            hub.route_stream.close()

    async def test_the_sdk_follows_reconnects_with_a_snapshot_and_stops(self):
        hub = self.hub()
        async with TestServer(self.app(hub)) as server:
            client = VPNHubClient(str(server.make_url('/')).rstrip('/'))
            stop, got = threading.Event(), queue.Queue()

            def follow():
                for item in client.watch(stop=stop, timeout=5, retry_seconds=0.05):
                    got.put(item)

            follower = asyncio.create_task(asyncio.to_thread(follow))
            take = lambda: asyncio.to_thread(got.get, True, 5)
            kind, snapshot = await take()
            self.assertEqual((kind, [r['id'] for r in snapshot['routes']]), ('snapshot', ['opera-0', 'opera-1']))
            second = hub.providers['opera-1']
            second.exit_ip = '8.8.8.99'
            hub.changed(second)
            hub.route_stream.refresh()
            kind, change = await take()
            self.assertEqual((kind, change['version'], change['route']['exit_ip']),
                             ('changed', snapshot['version'] + 1, '8.8.8.99'))
            # The provider drops the client: it says so, connects again, gets the table anew.
            for watcher in tuple(hub.route_stream.watchers):
                watcher.end('behind')
            self.assertEqual(await take(), ('lost', {'error': 'closed'}))
            kind, again = await take()
            self.assertEqual((kind, again['routes'][1]['exit_ip']), ('snapshot', '8.8.8.99'))
            stop.set()
            hub.route_stream.close()
            await asyncio.wait_for(follower, 5)


if __name__ == '__main__':
    unittest.main()
