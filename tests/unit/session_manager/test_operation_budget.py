"""Bound target I/O by the current session lifetime while readiness is pending."""
import unittest
from unittest.mock import patch

from request_gateway.session_manager.resource_http import HTTPResourceAdapter, HTTPResourceError
from request_gateway.session_manager.resource_session import ResourceSession

from tests.unit.session_manager.test_resource_session import Clock, FakeAdapter, FakeHub


class Response:
    status_code = 200

    def __init__(self, text='authorized'):
        self.text = text

    def close(self):
        pass


class OperationBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_operation_budget_is_available_during_validation_only_after_binding(self):
        wall, monotonic = Clock(), Clock()
        adapter, hub = FakeAdapter(wall), FakeHub(wall)
        observed = []
        original_validate = adapter.validate
        session = ResourceSession('fixture-resource', adapter=adapter, hub=hub,
                                  route=hub.next(domains=adapter.domains), clock=monotonic, wall_clock=wall)

        def validate(context, resource):
            observed.append((session.operation_remaining_seconds,
                             session.remaining_seconds, session.status['ready']))
            return original_validate(context, resource)

        adapter.validate = validate
        self.assertEqual(session.operation_remaining_seconds, 0)
        self.assertEqual(session.remaining_seconds, 0)
        await session.open_async()
        self.assertGreater(session.operation_remaining_seconds, 0)
        self.assertGreater(session.remaining_seconds, 0)
        await session.open_async()   # opening again revalidates
        await session.close_async()
        self.assertEqual(len(observed), 2)
        self.assertTrue(all(operation > 0 and ready_budget == 0 and not ready
                            for operation, ready_budget, ready in observed))
        self.assertEqual(session.operation_remaining_seconds, 0)
        self.assertEqual(session.remaining_seconds, 0)

    def test_native_http_timeout_keeps_monotonic_limit_across_wall_rollback_and_callbacks(self):
        wall, monotonic = Clock(), Clock()
        route = dict(proxy_url='http://fixture@127.0.0.1:19999', ends_at=wall()+900)
        adapter = HTTPResourceAdapter('https://example.org/account',
            accept=lambda response: response.text == 'authorized', acceptance_seconds=500,
            timeout=900, clock=wall, monotonic_clock=monotonic)
        context = adapter.open_context(route)
        self.addCleanup(context.close)
        timeouts = []

        def get(url, **options):
            timeouts.append(options['timeout'])
            return Response()

        with patch.object(context, 'get', side_effect=get):
            adapter.limit_remaining(context, 5)
            wall.now -= 600
            monotonic.now += 2
            adapter.validate_context(context, route)
            adapter.validate(context, 'fixture-resource')
            self.assertLessEqual(timeouts[-1], 3)
            self.assertGreater(timeouts[-1], 0)

            # A later callback advertises a larger budget. The original bound wins.
            adapter.limit_remaining(context, 900)
            monotonic.now += 2
            adapter.validate(context, 'fixture-resource')
            self.assertLessEqual(timeouts[-1], 1)
            self.assertGreater(timeouts[-1], 0)

            monotonic.now += 1
            before = len(timeouts)
            with self.assertRaises(HTTPResourceError):
                adapter.validate(context, 'fixture-resource')
            self.assertEqual(len(timeouts), before)

    async def test_post_solver_target_get_uses_short_solution_budget_after_wall_rollback(self):
        wall, monotonic = Clock(), Clock()
        authorized = [False]
        requests = []

        def accepted(response):
            permitted = response.text == 'authorized'
            return dict(accepted=permitted, reason=None if permitted else 'challenge')

        adapter = HTTPResourceAdapter('https://example.org/account',
            accept=accepted, acceptance_seconds=500, timeout=900,
            clock=wall, monotonic_clock=monotonic)
        adapter.observe_ip = lambda context: '8.8.8.8'
        hub = FakeHub(wall)

        class Managed:
            def __init__(self, **options):
                self.clock = monotonic
                self.deadline = min(monotonic()+8, monotonic()+options['max_remaining_seconds'])
                self.attempted = False
                self.ready = False

            def open(self):
                return self

            def close(self):
                pass

            async def solve_async(self, url):
                self.attempted, self.ready = True, True
                wall.now -= 600
                monotonic.now += 2
                authorized[0] = True

        def get(context, url, **options):
            requests.append((url, options['timeout']))
            return Response('authorized' if authorized[0] else 'challenge')

        with patch('curl_cffi.requests.Session.get', new=get), \
                patch('request_gateway.human_emulator.session.ManagedSession', Managed):
            session = ResourceSession('fixture-resource', adapter=adapter, hub=hub,
                    route=hub.next(domains=adapter.domains), solve_challenges=True, ttl_seconds=900,
                    clock=monotonic, wall_clock=wall)
            await session.open_async()
            try:
                self.assertTrue(session.status['ready'])
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[-1][0], adapter.target_url)
                self.assertGreater(requests[-1][1], 0)
                self.assertLessEqual(requests[-1][1], 6)
                self.assertLessEqual(session.operation_remaining_seconds, 6)
            finally:
                await session.close_async()
        self.assertEqual(len(hub.asked), 1)


if __name__ == '__main__':
    unittest.main()
