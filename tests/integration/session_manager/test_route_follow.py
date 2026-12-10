"""The session manager follows the route stream and reads the list while it is down."""
import asyncio
import queue
import unittest

from request_gateway.route_provider.vpn_hub.follow import RouteFollower
from request_gateway.session_manager.service import ROUTES_SECONDS, SEEN_SECONDS
from request_gateway.session_manager.sites import SITES

from tests.integration.session_manager.test_sessions import World, WorldHub, service_for


class StreamHub(WorldHub):
    """The world's provider with a route stream the test feeds by hand."""

    def __init__(self, world):
        super().__init__(world)
        self.events = queue.Queue()
        self.reads = 0
        self.stopped = False

    def routes(self):
        self.reads += 1
        return super().routes()

    def watch(self, *, stop=None):
        while not stop.is_set():
            try:
                yield self.events.get(timeout=0.02)
            except queue.Empty:
                pass
        self.stopped = True

    def snapshot(self):
        self.events.put(('snapshot', {'version': 1, **self.world.listing()}))


async def until(condition, seconds=5):
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError('condition not met')


class RouteFollowerTests(unittest.TestCase):
    """A client's copy of the route list follows the stream (D-155)."""

    def test_the_copy_follows_the_events_and_is_none_while_down(self):
        follower = RouteFollower(hub=None)
        self.assertIsNone(follower.table())
        follower.apply('snapshot', {'version': 4, 'ready': False,
                                    'routes': [{'id': 'a', 'exit_ip': '1.1.1.1'}, {'id': 'b', 'exit_ip': '2.2.2.2'}]})
        follower.apply('changed', {'version': 5, 'route': {'id': 'a', 'exit_ip': '1.1.1.9'}})
        follower.apply('removed', {'version': 6, 'id': 'b'})
        follower.apply('added', {'version': 7, 'route': {'id': 'c', 'exit_ip': '3.3.3.3'}})
        follower.apply('ready', {'version': 8, 'ready': True})
        self.assertEqual(follower.table(), (True, {'a': {'id': 'a', 'exit_ip': '1.1.1.9'},
                                                   'c': {'id': 'c', 'exit_ip': '3.3.3.3'}}))
        follower.apply('lost', {'error': 'closed'})
        self.assertIsNone(follower.table())


class FollowingServiceTests(unittest.IsolatedAsyncioTestCase):
    """The session manager closes a session on a route that went away or moved as the stream
    says, and reads the list while the stream is down (D-154, D-155)."""

    def setUp(self):
        self.world = World()
        self.hub = StreamHub(self.world)
        self.service = service_for(self.world, hub=self.hub)
        self.addAsyncCleanup(self.service.close_all)

    async def following(self):
        sessions = [await self.service.create('freelancehunt') for _ in range(3)]
        await self.service.reap()                     # the first reap starts the stream
        self.hub.snapshot()
        await until(lambda: self.service.watch.follower.table() is not None)
        return sessions

    async def test_a_removed_or_moved_route_closes_its_session_at_the_next_reap(self):
        sessions = await self.following()
        reads = self.hub.reads
        self.hub.events.put(('removed', {'version': 2, 'id': 'route-2'}))
        self.hub.events.put(('changed', {'version': 3, 'route': {**self.world.route_view('route-3'),
                                                                 'exit_ip': '10.0.0.99'}}))
        await until(lambda: 'route-2' not in self.service.watch.follower.table()[1]
                    and self.service.watch.follower.table()[1]['route-3']['exit_ip'] == '10.0.0.99')
        # No wait for ROUTES_SECONDS and no reading of the list: the stream told it.
        self.assertEqual(await self.service.reap(), 2)
        self.assertEqual(set(self.service.sessions), {sessions[0]['session_id']})
        self.assertEqual(self.hub.reads, reads)

    async def test_while_the_stream_is_down_the_list_is_read(self):
        await self.following()
        self.hub.events.put(('lost', {'error': 'closed'}))
        await until(lambda: self.service.watch.follower.table() is None)
        reads = self.hub.reads
        self.world.routes.pop('route-1')
        self.world.now += ROUTES_SECONDS
        self.assertEqual(await self.service.reap(), 1)
        self.assertEqual(self.hub.reads, reads + 1)
        self.world.routes.pop('route-2')
        self.assertEqual(await self.service.reap(), 0)   # read again only after ROUTES_SECONDS
        self.world.now += ROUTES_SECONDS
        self.assertEqual(await self.service.reap(), 1)

    async def test_a_route_missing_from_an_unready_table_closes_nothing(self):
        self.world.ready = False
        await self.following()
        self.hub.events.put(('removed', {'version': 2, 'id': 'route-1'}))
        await until(lambda: 'route-1' not in self.service.watch.follower.table()[1])
        self.assertEqual(await self.service.reap(), 0)

    async def test_closing_the_service_stops_following(self):
        await self.following()
        await self.service.close_all()
        await until(lambda: self.hub.stopped and not self.service.watch.follower.thread.is_alive())


class FirstChecksDueTests(unittest.IsolatedAsyncioTestCase):
    """A route new to the provider is due a first check on every site it serves (D-142)."""

    def setUp(self):
        self.world = World()
        self.hub = StreamHub(self.world)
        self.service = service_for(self.world, hub=self.hub)
        self.addAsyncCleanup(self.service.close_all)

    async def table(self, condition):
        await until(lambda: self.service.watch.follower.table() is not None
                    and condition(self.service.watch.follower.table()))

    def due(self):
        return sorted((site.name, route['id']) for site, route in self.service.first_checks_due())

    async def settled(self):
        self.assertEqual(self.due(), [])           # the first look starts the stream
        self.hub.snapshot()
        await self.table(lambda table: True)
        self.assertEqual(self.due(), [])           # what the provider had before: known

    async def add(self, name, address, *, service='fixture', version=2):
        self.world.routes[name] = address
        route = {**self.world.route_view(name), 'service': service}
        self.hub.events.put(('added', {'version': version, 'route': route}))
        await self.table(lambda table: name in table[1])

    async def test_a_route_listed_later_is_due_once_on_every_site(self):
        await self.settled()
        await self.add('route-9', '10.0.0.9')
        self.assertEqual(self.due(), [(name, 'route-9') for name in sorted(SITES)])
        self.assertEqual(self.due(), [])

    async def test_what_comes_before_the_provider_is_ready_is_known(self):
        self.world.ready = False
        await self.settled()
        await self.add('route-9', '10.0.0.9')
        self.assertEqual(self.due(), [])
        self.hub.events.put(('ready', {'version': 3, 'ready': True}))
        await self.table(lambda table: table[0])
        self.assertEqual(self.due(), [])            # the providers sent their lists again
        await self.add('route-10', '10.0.0.10', version=4)
        self.assertEqual(self.due(), [(name, 'route-10') for name in sorted(SITES)])

    async def test_a_route_whose_exit_ip_changed_is_new(self):
        await self.settled()
        moved = {**self.world.route_view('route-3'), 'exit_ip': '10.0.0.99'}
        self.hub.events.put(('changed', {'version': 2, 'route': moved}))
        await self.table(lambda table: table[1]['route-3']['exit_ip'] == '10.0.0.99')
        self.assertEqual(self.due(), [(name, 'route-3') for name in sorted(SITES)])

    async def test_a_tor_route_is_due_only_where_tor_serves(self):
        await self.settled()
        await self.add('tor-1', '198.51.100.7', service='tor')
        self.assertEqual(self.due(), [('trends', 'tor-1')])

    async def test_nothing_is_due_while_the_stream_is_down(self):
        await self.settled()
        self.hub.events.put(('lost', {'error': 'closed'}))
        await until(lambda: self.service.watch.follower.table() is None)
        self.world.routes['route-9'] = '10.0.0.9'
        self.assertEqual(self.due(), [])
        self.hub.snapshot()                         # back: what came meanwhile is due
        await self.table(lambda table: 'route-9' in table[1])
        self.assertEqual(self.due(), [(name, 'route-9') for name in sorted(SITES)])

    async def test_a_route_unlisted_for_a_day_is_new_when_it_comes_back(self):
        await self.settled()
        for gone, version in ((SEEN_SECONDS - 1, 2), (SEEN_SECONDS, 4)):
            self.hub.events.put(('removed', {'version': version, 'id': 'route-2'}))
            await self.table(lambda table: 'route-2' not in table[1])
            self.world.now += gone
            self.assertEqual(self.due(), [])
            await self.add('route-2', '10.0.0.2', version=version + 1)
            if gone < SEEN_SECONDS:
                self.assertEqual(self.due(), [])    # back within the day: known
        self.assertEqual(self.due(), [(name, 'route-2') for name in sorted(SITES)])


if __name__ == '__main__':
    unittest.main()
