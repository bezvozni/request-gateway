"""Tor's adapter keeps a stock of circuits with different exits as routes."""
import asyncio
import contextlib
import io
import json
from pathlib import Path
import unittest

from request_gateway.route_provider import network
from request_gateway.route_provider.tor import container
from request_gateway.route_provider.tor.circuits import TorCircuits, route_id
from request_gateway.route_provider.providers import supervisor


class Exits:
    """Tor as the adapter sees it: each circuit (user name) keeps the exit it got first."""

    def __init__(self, *exits):
        self.queue = list(exits)
        self.by_user = {}
        self.down = False
        self.asked = []

    async def __call__(self, upstream):
        self.asked.append(upstream)
        if self.down:
            raise ConnectionRefusedError('tor is not up yet')
        user = upstream.split('//', 1)[1].split(':', 1)[0]
        if user not in self.by_user:
            self.by_user[user] = self.queue.pop(0)
        return self.by_user[user]


class TorCircuitsTests(unittest.IsolatedAsyncioTestCase):
    """Tor is a provider like the others (D-124, D-155): a circuit that changes its exit is
    dropped, never moved to the new IP."""

    def circuits(self, exits, count=2, **options):
        self.now = 1000.0
        self.events = []
        return TorCircuits('tor', count=count, observe=exits, clock=lambda: self.now,
                           log=lambda event, **fields: self.events.append((event, fields)), **options)

    async def test_a_stock_of_circuits_with_their_exit_and_end_as_routes(self):
        exits = Exits('198.51.100.10', '198.51.100.20')
        tor = self.circuits(exits, max_seconds=1500)
        await tor.tick()
        routes = tor.routes()
        self.assertEqual([r['id'] for r in routes], ['tor-198-51-100-10', 'tor-198-51-100-20'])
        self.assertEqual({r['exit_ip'] for r in routes}, {'198.51.100.10', '198.51.100.20'})
        self.assertEqual({r['ends_at'] for r in routes}, {2500.0})
        # The adapter observes on its own address; the route provider reaches the same
        # circuit (the same user name) at the container's name.
        for route, asked in zip(routes, exits.asked):
            self.assertTrue(asked.endswith('@127.0.0.1:19051'))
            self.assertTrue(route['upstream'].endswith('@tor:19051'))
            self.assertEqual(route['upstream'].split('@')[0], asked.split('@')[0])
        self.assertEqual(set(routes[0]), {'id', 'upstream', 'exit_ip', 'ends_at'})
        await tor.tick()
        self.assertEqual(len(exits.asked), 2)   # the stock is full: nothing new

    async def test_an_exit_that_repeats_is_one_route(self):
        exits = Exits('198.51.100.10', '198.51.100.10', '198.51.100.30')
        tor = self.circuits(exits)
        await tor.tick()
        self.assertEqual([r['id'] for r in tor.routes()], ['tor-198-51-100-10'])
        self.assertEqual(self.events[-1], ('circuits', {'added': 1, 'repeated': 1, 'failed': 0, 'routes': 1}))
        await tor.tick()
        self.assertEqual([r['id'] for r in tor.routes()], ['tor-198-51-100-10', 'tor-198-51-100-30'])

    async def test_a_route_near_its_end_gets_a_successor_and_goes_at_its_end(self):
        exits = Exits('198.51.100.10', '198.51.100.20')
        tor = self.circuits(exits, count=1, max_seconds=1500, renew_seconds=300, recheck_seconds=10**6)
        await tor.tick()
        self.now += 1199
        await tor.tick()
        self.assertEqual(len(tor.routes()), 1)
        self.now += 2      # 299 s left: a successor
        await tor.tick()
        self.assertEqual([r['id'] for r in tor.routes()], ['tor-198-51-100-10', 'tor-198-51-100-20'])
        self.now += 299    # the first one's end
        self.assertEqual([r['id'] for r in tor.routes()], ['tor-198-51-100-20'])
        await tor.tick()
        self.assertEqual(list(tor.circuits), ['tor-198-51-100-20'])

    async def test_a_circuit_that_changed_its_exit_is_dropped_and_replaced(self):
        exits = Exits('198.51.100.10', '198.51.100.20')
        tor = self.circuits(exits, count=1, recheck_seconds=120)
        await tor.tick()
        (user,) = exits.by_user
        exits.by_user[user] = '198.51.100.99'   # Tor rebuilt the circuit elsewhere
        self.now += 60
        await tor.tick()
        self.assertEqual([r['id'] for r in tor.routes()], ['tor-198-51-100-10'])
        self.now += 60
        await tor.tick()
        self.assertEqual([r['id'] for r in tor.routes()], ['tor-198-51-100-20'])
        self.assertIn(('circuit_moved', {}), self.events)

    async def test_an_unreachable_tor_gives_no_routes_and_is_logged_rarely(self):
        exits = Exits('198.51.100.10')
        exits.down = True
        tor = self.circuits(exits, count=1)
        for _ in range(12):
            await tor.tick()
        self.assertEqual(tor.routes(), [])
        self.assertEqual([fields['rounds'] for event, fields in self.events if event == 'circuits_failing'], [1, 10])
        exits.down = False
        await tor.tick()
        self.assertEqual(len(tor.routes()), 1)
        self.assertEqual(tor.failures, 0)

    async def test_start_and_stop_run_the_rounds_in_their_own_thread(self):
        exits = Exits('198.51.100.10')
        tor = self.circuits(exits, count=1)
        tor.start()
        for _ in range(200):
            if tor.routes():
                break
            await asyncio.sleep(0.01)
        tor.stop()
        self.assertEqual(len(tor.routes()), 1)
        self.assertFalse(tor.thread.is_alive())

    def test_a_routes_id_is_its_exit(self):
        self.assertEqual(route_id('198.51.100.10'), 'tor-198-51-100-10')
        self.assertEqual(route_id('2001:db8::1'), 'tor-2001-db8--1')


class TorContainerTests(unittest.TestCase):
    def test_the_container_runs_tor_and_its_adapter_and_sends_to_routes(self):
        plan = container.build({'TOR_CIRCUITS': '40'}, supervisor.place('tor', {}))
        self.assertEqual([c.command for c in plan.clients], [['tor', '-f', '/etc/tor/torrc']])
        self.assertTrue(plan.clients[0].stdout)
        self.assertEqual(plan.routes, [])
        self.assertEqual((plan.adapter.count, plan.adapter.address), (32, 'tor:19051'))
        self.assertEqual(container.build({}, supervisor.place('tor', {})).adapter.count, 6)

    def test_plan_names_the_adapter(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            supervisor.main('tor', 'tor', container.build, argv=['--plan'])
        report = json.loads(out.getvalue())
        self.assertEqual((report['provider'], report['clients'], report['adapter']), ('tor', ['tor'], 'TorCircuits'))


class TorrcTests(unittest.TestCase):
    """The torrc keeps a circuit's exit for its route (#16)."""

    def settings(self):
        torrc = Path(container.__file__).with_name('container.torrc').read_text(encoding='utf-8')
        pairs = (line.split(None, 1) for line in torrc.splitlines() if line.strip() and not line.startswith('#'))
        return {key: value.strip() for key, value in pairs}

    def test_conflux_is_off(self):
        self.assertEqual(self.settings()['ConfluxEnabled'], '0')

    def test_a_slow_exit_times_the_client_out_before_tor_moves_the_stream(self):
        self.assertGreater(int(self.settings()['CircuitStreamTimeout']), network.HEADERS_SECONDS)


if __name__ == '__main__':
    unittest.main()
