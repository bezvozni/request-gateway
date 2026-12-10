"""Providers send their whole list of routes to the route provider."""
import asyncio
import contextlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from request_gateway.route_provider.vpn_hub.server import VPNHub, VPNHubError

from tests.support.hub import settle_check_save


def route(name, port, **extra):
    return {'id': name, 'upstream': f'http://127.0.0.1:{port}', **extra}


class ProviderPushTests(unittest.IsolatedAsyncioTestCase):
    """Providers send their routes; the route provider gathers, checks and lists them (D-155)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.hub = VPNHub({'providers': [route('own', 25000, service='opera')]}, self.root)
        self.output = io.StringIO()

    async def asyncSetUp(self):
        async def check(provider):
            provider.healthy, provider.exit_ip = True, '203.0.113.' + provider.id[-1]
        patches = (patch.object(self.hub, 'check', new=AsyncMock(side_effect=check)),
                   patch.object(self.hub, 'check_connection', new=AsyncMock()))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.push([route('psiphon-0', 18100), route('psiphon-1', 18101)])

    async def asyncTearDown(self):
        self.hub.stop_event.set()
        await asyncio.gather(*self.hub.tasks, return_exceptions=True)
        await settle_check_save(self.hub)

    def push(self, items, name='psiphon'):
        with contextlib.redirect_stdout(self.output):
            return self.hub.apply_pushed_routes(name, items)

    def events(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def attach(self, provider):
        """An open connection on the route; returns the closed writers."""
        closed = []

        class Writer:
            def close(self):
                closed.append(provider.id)

        provider.writers.add(Writer())
        return closed

    def ready(self, name):
        provider = self.hub.providers[name]
        provider.healthy, provider.exit_ip = True, '198.51.100.' + name[-1]
        return provider

    async def settle(self, name):
        for _ in range(200):
            provider = self.hub.providers.get(name)
            if provider is not None and provider.healthy:
                return provider
            await asyncio.sleep(0.01)
        self.fail(f'{name} was never checked')

    async def test_sent_routes_are_the_providers_and_are_checked_and_offered(self):
        added = await self.settle('psiphon-1')
        self.assertEqual(added.service, 'psiphon')
        self.assertIs(self.hub.route('psiphon-1'), added)
        self.assertEqual(self.events()[0], {'hub': 'provider_routes', 'provider': 'psiphon', 'added': 2,
                                            'removed': 0, 'changed': 0, 'updated': 0, 'routes': 2})
        status = self.hub.status()['pushed']['psiphon']
        self.assertEqual(status['routes'], 2)
        self.assertLessEqual(status['heard_at'], time.time())

    async def test_a_route_missing_from_the_latest_list_closes_its_connections(self):
        removed = self.ready('psiphon-1')
        closed = self.attach(removed)
        self.assertEqual(self.push([route('psiphon-0', 18100)])['removed'], 1)
        self.assertNotIn('psiphon-1', self.hub.providers)
        self.assertTrue(removed.retired)
        self.assertEqual(closed, ['psiphon-1'])
        self.assertIsNone(self.hub.route('psiphon-1'))
        self.assertNotIn('psiphon-1', [r['id'] for r in self.hub.routes()['routes']])

    async def test_a_new_upstream_or_exit_is_a_new_route_and_the_old_one_closes(self):
        old = self.ready('psiphon-0')
        old.speed = {'download_mbps': 9}
        closed = self.attach(old)
        self.assertEqual(self.push([route('psiphon-0', 18110), route('psiphon-1', 18101)])['changed'], 1)
        new = self.hub.providers['psiphon-0']
        self.assertIsNot(new, old)
        self.assertEqual((new.upstream, new.speed), ('http://127.0.0.1:18110', {}))
        self.assertTrue(old.retired)
        self.assertEqual(closed, ['psiphon-0'])
        # The exit the provider found is part of the route: another one is another route.
        self.push([route('psiphon-0', 18110, exit_ip='198.51.100.7'), route('psiphon-1', 18101)])
        self.assertIsNot(self.hub.providers['psiphon-0'], new)
        self.assertEqual(self.hub.providers['psiphon-0'].config['discovery_exit_ip'], '198.51.100.7')

    async def test_a_new_pool_or_end_keeps_the_route_and_its_connections(self):
        provider = self.ready('psiphon-0')
        closed = self.attach(provider)
        ends = time.time() + 600
        result = self.push([route('psiphon-0', 18100, pool='p', ends_at=ends), route('psiphon-1', 18101)])
        self.assertEqual(result, {'added': 0, 'removed': 0, 'changed': 0, 'updated': 1})
        self.assertIs(self.hub.providers['psiphon-0'], provider)
        self.assertEqual((provider.config['pool'], provider.ends), ('p', ends))
        self.assertEqual(self.hub.route_view(provider)['ends_at'], ends)
        self.assertEqual(closed, [])

    async def test_the_same_list_again_changes_nothing(self):
        before = dict(self.hub.providers)
        closed = self.attach(self.ready('psiphon-1'))
        self.output = io.StringIO()
        result = self.push([route('psiphon-0', 18100), route('psiphon-1', 18101)])
        self.assertEqual(result, {'added': 0, 'removed': 0, 'changed': 0, 'updated': 0})
        self.assertTrue(all(a is b for a, b in zip(self.hub.providers.values(), before.values())))
        self.assertEqual(closed, [])
        self.assertEqual(self.events(), [])

    async def test_a_bad_list_changes_nothing(self):
        before = dict(self.hub.providers)
        cases = {
            'not a list': ({'id': 'psiphon-0'}, 'invalid_routes'),
            'not a route': ([['psiphon-0']], 'invalid_route'),
            'no upstream': ([{'id': 'psiphon-0'}], 'invalid_route'),
            'unknown field': ([route('psiphon-0', 18100, command=['sh'])], 'invalid_route'),
            'service field': ([route('psiphon-0', 18100, service='opera')], 'invalid_route'),
            'duplicate': ([route('psiphon-0', 18100), route('psiphon-0', 18101)], 'duplicate_route_id'),
            "another provider's id": ([route('own', 18100)], 'route_id_taken'),
            'remote upstream': ([{'id': 'psiphon-0', 'upstream': 'http://192.0.2.1:80'}], 'upstream_must_be_loopback'),
            'no port': ([{'id': 'psiphon-0', 'upstream': 'http://127.0.0.1'}], 'invalid_upstream'),
            'upstream not text': ([{'id': 'psiphon-0', 'upstream': 5}], 'invalid_upstream'),
            'id not text': ([{'id': 5, 'upstream': 'http://127.0.0.1:18100'}], 'invalid_route_id'),
            'id with a colon': ([route('psiphon:0', 18100)], 'invalid_route_id'),
            'bad exit': ([route('psiphon-0', 18100, exit_ip='nowhere')], 'invalid_exit_ip'),
            'bad end': ([route('psiphon-0', 18100, ends_at='soon')], 'invalid_ends_at'),
        }
        for name, (payload, error) in cases.items():
            with self.subTest(name):
                with self.assertRaises(VPNHubError) as caught:
                    self.push(payload)
                self.assertEqual(caught.exception.code, error)
                self.assertEqual(self.hub.providers, before)
                self.assertFalse(any(p.retired for p in before.values()))
        with self.assertRaises(VPNHubError) as caught:
            self.push([], name='Bad/Name')
        self.assertEqual(caught.exception.code, 'invalid_provider')

    async def test_a_route_past_its_end_is_not_taken_and_ends_when_its_time_comes(self):
        now = time.time()
        self.push([route('tor-1', 19051, ends_at=now - 1), route('tor-2', 19052, ends_at=now + 60)], name='tor')
        self.assertNotIn('tor-1', self.hub.providers)
        ended = self.ready('tor-2')
        closed = self.attach(ended)
        ended.ends = time.time() - 1
        self.assertIsNone(self.hub.route('tor-2'))
        self.hub.prune()
        self.assertNotIn('tor-2', self.hub.providers)
        self.assertEqual((ended.error, closed), ('route_ended', ['tor-2']))
        self.assertEqual(self.hub.pushed['tor']['ids'], set())

    async def test_a_silent_provider_loses_its_routes_and_gets_them_back_when_it_sends(self):
        closed = self.attach(self.ready('psiphon-0'))
        self.hub.config['provider_silence_seconds'] = 60
        with contextlib.redirect_stdout(self.output):
            self.hub.forget_silent_providers(time.time() + 59)
            self.assertIn('psiphon-0', self.hub.providers)
            self.hub.forget_silent_providers(time.time() + 61)
        self.assertEqual(set(self.hub.providers), {'own'})
        self.assertEqual(closed, ['psiphon-0'])
        self.assertNotIn('psiphon', self.hub.pushed)
        self.assertEqual(self.events()[-1], {'hub': 'provider_silent', 'provider': 'psiphon', 'routes': 2})
        self.assertEqual(self.push([route('psiphon-0', 18100)])['added'], 1)

    async def test_routes_are_not_ready_while_the_providers_may_still_send(self):
        for provider in self.hub.providers.values():
            provider.initialized = True
        self.hub.config['provider_grace_seconds'] = 30
        self.assertFalse(self.hub.routes()['ready'])
        self.hub.started_at -= 31
        self.assertTrue(self.hub.routes()['ready'])

    async def test_the_api_takes_a_providers_whole_list(self):
        async with TestServer(self.hub.api_app()) as server, ClientSession() as http:
            url = server.make_url('/v1/providers/hide_me/routes')
            with contextlib.redirect_stdout(self.output):
                async with http.put(url, json={'routes': [route('hide-me-nl', 18250)]}) as response:
                    self.assertEqual((response.status, await response.json()), (200, {
                        'provider': 'hide_me', 'routes': 1, 'added': 1, 'removed': 0, 'changed': 0, 'updated': 0}))
                async with http.put(url, json=[route('hide-me-nl', 18250)]) as response:
                    self.assertEqual((response.status, await response.json()), (400, {'error': 'invalid_request'}))
                async with http.put(url, json={'routes': [route('own', 18250)]}) as response:
                    self.assertEqual((response.status, await response.json()), (409, {'error': 'route_id_taken'}))
                # A big provider's list fits: a thousand routes.
                many = [route(f'hide-me-{index}', 18250) for index in range(1000)]
                async with http.put(url, json={'routes': many}) as response:
                    self.assertEqual((await response.json())['routes'], 1000)
                async with http.put(url, json={'routes': []}) as response:
                    self.assertEqual((await response.json())['removed'], 1000)
        self.assertEqual(self.hub.pushed['hide_me']['ids'], set())

    async def test_watchers_of_a_removed_route_stop(self):
        provider = self.hub.providers['psiphon-0']
        self.hub.retire_provider(provider)
        await asyncio.wait_for(self.hub.watch_provider(provider), 1)


if __name__ == '__main__':
    unittest.main()
