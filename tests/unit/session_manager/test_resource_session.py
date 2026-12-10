"""Resource readiness on a given route against isolated adapters and route provider state."""
import asyncio
from copy import deepcopy
import io
import traceback
import unittest
import urllib.error
from unittest.mock import patch

from request_gateway.session_manager.resource_session import ResourceSession, ResourceSessionError
from request_gateway.human_emulator.errors import SolverUnsettled


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeHub:
    """The route provider as a session sees it: ``next`` gives a route, ``route``
    reads one still listed. It also stands for the pinggy service, whose grants let the
    solver in. Nothing is held or released."""

    def __init__(self, clock):
        self.clock = clock
        self.routes = {}
        self.asked = []
        self.reads = []
        self.grants = {}
        self.granted = []
        self.revoked = []
        self.refusal = None
        self.ends = False   # a source route (a Tor circuit) has an end of its own
        self.next_id = 0

    def next(self, *, exclude=(), domains=(), source=None):
        self.asked.append(dict(exclude=tuple(exclude), domains=tuple(domains), source=source))
        if self.refusal is not None:
            error, self.refusal = self.refusal, None
            raise error
        self.next_id += 1
        route_id = f'fixture-{self.next_id}'
        self.routes[route_id] = dict(id=route_id, service='fixture', exit_ip='8.8.8.8', latency_ms=10,
                                     ends_at=self.clock() + 300 if self.ends else None,
                                     proxy_url=f'http://{route_id}@127.0.0.1:1')
        return deepcopy(self.routes[route_id])

    def route(self, route_id):
        self.reads.append(route_id)
        route = self.routes.get(route_id)
        if route is None or route['ends_at'] is not None and route['ends_at'] <= self.clock():
            return None
        return deepcopy(route)

    def grant(self, route_id, domains, seconds=600):
        route = self.routes[route_id]
        grant_id = f'g{len(self.granted) + 1}'
        grant = dict(grant_id=grant_id, route=route_id, exit_ip=route['exit_ip'], domains=list(domains),
                     ends_at=self.clock() + seconds,
                     external_proxy_url=f'http://{grant_id}:fixture-pass@proxy.invalid:1234')
        self.grants[grant_id] = grant
        self.granted.append(deepcopy(grant))
        return deepcopy(grant)

    def revoke(self, grant_id):
        self.revoked.append(grant_id)
        return dict(revoked=self.grants.pop(grant_id, None) is not None)


def refusal(code, status=503):
    """The provider's refusal as the SDK raises it."""
    body = ('{"error":"%s"}' % code).encode()
    return urllib.error.HTTPError('http://fixture.invalid', status, code, {}, io.BytesIO(body))


class FakeAdapter:
    target_url = 'https://example.org/account'
    domains = ('example.org',)
    identity = 'fixture-http-v1'

    def __init__(self, clock):
        self.clock = clock
        self.address = '8.8.8.8'
        self.accepted = True
        self.expiry = None
        self.resource = None
        self.opened = []
        self.validation_calls = 0

    def open_context(self, route):
        context = dict(closed=False, cookies=[dict(name='auth', value='test-value',
            domain='example.org', path='/account', secure=True, expires=self.clock()+200,
            rest={'HttpOnly': True, 'SameSite': 'Lax'})], user_agent='fixture-UA')
        self.opened.append(context)
        return context

    def observe_ip(self, context):
        if context['closed']:
            raise AssertionError('Closed context used')
        return self.address

    def validate_context(self, context, route):
        return context is not None and not context['closed']

    def managed_options(self, context):
        return {'http': context}

    def validate(self, context, resource):
        self.validation_calls += 1
        return dict(accepted=self.accepted, resource=self.resource or resource,
                    expires_at=self.expiry if self.expiry is not None else self.clock()+100,
                    reason='accepted' if self.accepted else 'challenge')

    def snapshot(self, context):
        return dict(state=deepcopy({k: v for k, v in context.items() if k != 'closed'}),
                    expires_at=min(cookie['expires'] for cookie in context['cookies']))

    def close_context(self, context):
        context['closed'] = True


class ResourceSessionTests(unittest.IsolatedAsyncioTestCase):
    """A session is ready only when its site accepts it on the route's own exit IP (D-042)."""

    def setUp(self):
        self.clock = Clock()
        self.hub = FakeHub(self.clock)
        self.adapter = FakeAdapter(self.clock)

    def session(self, **options):
        """A session on a route the session manager took for it."""
        values = dict(adapter=self.adapter, hub=self.hub, grants=self.hub,
                      clock=self.clock, wall_clock=self.clock)
        values.update(options)
        if 'route' not in values:
            values['route'] = values['hub'].next(domains=tuple(values['adapter'].domains))
        session = ResourceSession('fixture-resource', **values)
        self.addAsyncCleanup(session.close_async)
        return session

    async def test_context_requires_acceptance_and_an_owned_context_closes_with_the_session(self):
        session = self.session()
        with self.assertRaises(ResourceSessionError):
            _ = session.context
        self.assertIs(await session.open_async(), session)
        context = session.context
        route_id = session.route['id']
        self.assertEqual(context['user_agent'], 'fixture-UA')
        self.assertEqual(self.adapter.validation_calls, 1)
        await session.close_async()
        self.assertTrue(context['closed'])
        # Nothing is released: the route stays listed for anyone.
        self.assertIn(route_id, self.hub.routes)
        with self.assertRaises(ResourceSessionError):
            _ = session.context
        with self.assertRaises(ResourceSessionError) as caught:
            await session.open_async()
        self.assertEqual(caught.exception.code, 'resource_session_closed')

    async def test_a_route_without_an_end_is_bounded_by_the_sessions_own_window(self):
        # A VPN route has no fixed end: the session's operations still have one,
        # its own ttl_seconds, under the target's acceptance.
        self.adapter.expiry = self.clock() + 5000
        session = await self.session(ttl_seconds=600).open_async()
        self.assertIsNone(session.route['ends_at'])
        self.assertTrue(session.status['ready'])
        self.assertEqual(session.status['expires_at'], self.clock() + 600)

    async def test_a_route_with_an_end_bounds_the_session(self):
        self.hub.ends = True
        self.adapter.expiry = self.clock() + 5000
        session = await self.session(ttl_seconds=600).open_async()
        self.assertEqual(session.status['expires_at'], self.clock() + 300)
        self.clock.now += 301
        self.assertFalse(session.status['ready'])
        with self.assertRaises(ResourceSessionError):
            _ = session.context

    async def test_a_route_gone_or_moved_to_another_ip_ends_the_session(self):
        for change, code in (('gone', 'resource_route_gone'), ('ip', 'resource_route_changed'),
                             ('proxy', 'resource_proxy_changed')):
            with self.subTest(change=change):
                session = self.session()
                route_id = session.route['id']
                original_validate = FakeAdapter.validate.__get__(self.adapter)

                def moved(context, resource):
                    # The route changes while the site's page is being checked.
                    if change == 'gone':
                        self.hub.routes.pop(route_id)
                    elif change == 'ip':
                        self.hub.routes[route_id]['exit_ip'] = '1.1.1.1'
                    else:
                        self.hub.routes[route_id]['proxy_url'] = 'http://other@127.0.0.1:2'
                    return original_validate(context, resource)
                self.adapter.validate = moved
                with self.assertRaises(ResourceSessionError) as caught:
                    await session.open_async()
                self.assertEqual(caught.exception.code, code)
                with self.assertRaises(ResourceSessionError):
                    _ = session.context
                self.assertTrue(self.adapter.opened[-1]['closed'])

    async def test_target_rejection_never_returns_context(self):
        self.adapter.accepted = False
        with self.assertRaises(ResourceSessionError):
            await self.session().open_async()
        self.assertTrue(self.adapter.opened[0]['closed'])

    async def test_missing_opened_context_cannot_be_reported_ready(self):
        self.adapter.open_context = lambda route: None
        with self.assertRaises(ResourceSessionError):
            await self.session().open_async()

    async def test_acceptance_must_name_resource_and_have_finite_future_expiry(self):
        cases = [('wrong-resource', None), (None, float('nan')), (None, 999), (None, float('inf'))]
        for resource, expiry in cases:
            with self.subTest(resource=resource, expiry=expiry):
                self.adapter.resource, self.adapter.expiry = resource, expiry
                with self.assertRaises(ResourceSessionError):
                    await self.session().open_async()
                self.assertTrue(self.adapter.opened[-1]['closed'])

    async def test_observed_ip_must_match_the_route_before_target_request(self):
        self.adapter.address = '1.1.1.1'
        with self.assertRaises(ResourceSessionError):
            await self.session().open_async()
        self.assertEqual(self.adapter.validation_calls, 0)

    async def test_ip_change_during_accepted_target_request_never_returns_ready(self):
        original_validate = self.adapter.validate

        def changed(context, resource):
            result = original_validate(context, resource)
            self.adapter.address = '1.1.1.1'
            return result
        self.adapter.validate = changed
        with self.assertRaises(ResourceSessionError):
            await self.session().open_async()
        self.assertEqual(self.adapter.validation_calls, 1)

    async def test_adapter_validation_exception_does_not_expose_private_text(self):
        private = 'cookie=fixture-secret http://user:private-password@proxy.invalid:1234'

        def failed_validation(context, resource):
            raise RuntimeError(private)
        self.adapter.validate = failed_validation
        with self.assertRaises(ResourceSessionError) as caught:
            await self.session().open_async()
        outward = ''.join(traceback.format_exception(caught.exception))
        self.assertNotIn(private, outward)
        self.assertNotIn('fixture-secret', outward)
        self.assertNotIn('private-password', outward)

    async def test_borrowed_context_and_route_remain_the_callers(self):
        route = self.hub.next(domains=('example.org',))
        context = self.adapter.open_context(route)
        session = self.session(route=route, context=context)
        await session.open_async()
        self.assertIs(session.context, context)
        await session.close_async()
        self.assertFalse(context['closed'])
        self.assertEqual(len(self.hub.asked), 1)
        self.assertIn(route['id'], self.hub.routes)

    async def test_expiry_guards_the_context(self):
        session = await self.session().open_async()
        self.clock.now += 101
        with self.assertRaises(ResourceSessionError):
            _ = session.context

    async def test_public_remaining_lifetime_uses_monotonic_time_after_wall_rollback(self):
        monotonic = Clock()
        session = self.session(clock=monotonic)
        self.assertEqual(session.remaining_seconds, 0)
        await session.open_async()
        original = session.remaining_seconds
        self.clock.now -= 1000
        monotonic.now += 10
        self.assertEqual(session.remaining_seconds, original-10)
        self.assertEqual(session.status['remaining_seconds'], original-10)
        monotonic.now += 1000
        self.assertEqual(session.remaining_seconds, 0)
        self.assertFalse(session.status['ready'])
        await session.close_async()
        self.assertEqual(session.remaining_seconds, 0)

    async def test_opening_again_revalidates_and_a_new_challenge_ends_the_context(self):
        session = await self.session().open_async()
        self.adapter.accepted = False
        with self.assertRaises(ResourceSessionError):
            await session.open_async()
        with self.assertRaises(ResourceSessionError):
            _ = session.context
        self.assertTrue(self.adapter.opened[0]['closed'])

    async def test_a_challenge_is_solved_once_and_the_target_must_accept_it(self):
        adapter, clock = self.adapter, self.clock
        adapter.accepted = False
        created, submissions = [], []

        class Managed:
            def __init__(self, **options):
                created.append(options)
                self.clock = options.get('clock', clock)
                self.deadline = self.clock()+40
                self.attempted, self.ready, self.closed = False, False, False

            def open(self):
                return self

            def close(self):
                self.closed = True

            async def solve_async(self, target):
                self.attempted, self.ready = True, True
                submissions.append(target)
                adapter.accepted = True
        with patch('request_gateway.human_emulator.session.ManagedSession', Managed):
            session = await self.session(solve_challenges=True).open_async()
            self.assertTrue(session.status['ready'])
            self.assertLessEqual(session.status['expires_at'], 1040)
            self.assertEqual(adapter.validation_calls, 2)
            self.assertEqual(submissions, [adapter.target_url])
            self.assertEqual(len(created), 1)
            self.assertIs(created[0]['route'], session.route)
            self.assertEqual(created[0]['domains'], ('example.org',))

    async def test_unsettled_managed_solve_propagates_without_resubmission(self):
        self.adapter.accepted = False
        submissions = []
        unsettled = SolverUnsettled('fixture_unknown_paid_outcome')

        class Managed:
            def __init__(self, **options):
                self.clock = options['clock']
                self.deadline = self.clock()+40
                self.attempted, self.ready, self.closed = False, False, False

            def open(self):
                return self

            def close(self):
                self.closed = True

            async def solve_async(self, target):
                self.attempted = True
                submissions.append(target)
                raise unsettled
        with patch('request_gateway.human_emulator.session.ManagedSession', Managed):
            session = self.session(solve_challenges=True)
            with self.assertRaises(SolverUnsettled) as caught:
                await session.open_async()
            self.assertIs(caught.exception, unsettled)
            with self.assertRaises(ResourceSessionError):
                await session.open_async()
        self.assertEqual(submissions, [self.adapter.target_url])
        self.assertTrue(self.adapter.opened[0]['closed'])

    async def test_async_browser_callbacks_use_owning_event_loop(self):
        expected_loop = asyncio.get_running_loop()
        base = FakeAdapter(self.clock)

        class BrowserAdapter:
            target_url, domains, identity = base.target_url, base.domains, 'fixture-browser-profile-one'

            async def open_context(self, route):
                self.check_loop()
                return base.open_context(route)

            async def observe_ip(self, context):
                self.check_loop()
                return base.observe_ip(context)

            async def validate_context(self, context, route):
                self.check_loop()
                return base.validate_context(context, route)

            async def validate(self, context, resource):
                self.check_loop()
                return base.validate(context, resource)

            async def close_context(self, context):
                self.check_loop()
                base.close_context(context)

            def check_loop(self):
                if asyncio.get_running_loop() is not expected_loop:
                    raise AssertionError('Browser callback moved off owning loop')
        session = self.session(adapter=BrowserAdapter())
        await session.open_async()
        context = session.context
        self.assertFalse(context['closed'])
        await session.close_async()
        self.assertTrue(context['closed'])
        self.assertEqual(len(self.hub.asked), 1)

    async def test_cancellation_waits_for_open_callback_and_cleans_its_result(self):
        started, finish = asyncio.Event(), asyncio.Event()

        class Adapter(FakeAdapter):
            async def open_context(self, route):
                started.set()
                await finish.wait()
                return super().open_context(route)
        adapter = Adapter(self.clock)
        session = self.session(adapter=adapter)
        task = asyncio.create_task(session.open_async())
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(adapter.opened[0]['closed'])


if __name__ == '__main__':
    unittest.main()
