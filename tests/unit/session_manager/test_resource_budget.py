"""The session's window bounds the native ManagedSession it hands a challenge to."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from request_gateway.human_emulator.session import ManagedSession
from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway.session_manager.resource_session import ResourceSession, ResourceSessionError
from request_gateway.session_manager.solving import WORKFLOW

from tests.unit.session_manager.test_resource_session import Clock, FakeHub, FakeAdapter


class BrowserChallengeAdapter(FakeAdapter):
    identity = 'fixture-browser-budget-v1'

    def __init__(self, clock):
        super().__init__(clock)
        self.resource_ip_calls = 0
        self.native_ip_calls = 0
        self.options_delay = 0
        self.native_ip_delay = 0
        self.reject_after_apply = False

    def managed_options(self, context):
        self.clock.now += self.options_delay
        async def observe():
            self.native_ip_calls += 1
            self.clock.now += self.native_ip_delay
            return self.address
        async def apply(url, result):
            context['applied'] = True
            context['user_agent'] = result['user_agent']
            return {'applied': True}
        return {'observe_ip': observe, 'apply_solution': apply}

    def observe_ip(self, context):
        self.resource_ip_calls += 1
        return super().observe_ip(context)

    def validate(self, context, resource):
        accepted = bool(context.get('applied')) and not self.reject_after_apply
        return {'accepted': accepted, 'resource': resource,
                'reason': 'accepted' if accepted else 'challenge',
                'expires_at': self.clock()+180}


class ResourceBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.hub = FakeHub(self.clock)
        self.adapter = BrowserChallengeAdapter(self.clock)
        self.solver = Mock(timeout=20, domains=('example.org',), proxy_domains=())
        self.solver.solve.return_value = {'cookies': {'fixture': 'synthetic-token'},
                                         'user_agent': 'fixture-UA', 'expires_in': 120}
        self.route = self.hub.next(domains=('example.org',))
        self.context = self.adapter.open_context(self.route)
        self.factory = patch.object(WORKFLOW, 'create_solver', return_value=self.solver)
        self.factory.start()
        self.addCleanup(self.factory.stop)

    def session(self, window):
        """A re-solve's session: the window is its ``ttl_seconds`` on a route with no end."""
        session = ResourceSession('fixture-resource', adapter=self.adapter, hub=self.hub, grants=self.hub,
            route=self.route, context=self.context, solve_challenges=True,
            ttl_seconds=window, clock=self.clock, wall_clock=self.clock)
        self.addAsyncCleanup(session.close_async)
        return session

    def assert_borrowed_intact(self, original):
        self.assertEqual(self.route, original)
        self.assertFalse(self.context['closed'])
        self.assertEqual(len(self.hub.asked), 1)
        # A grant lives for one solve only.
        self.assertEqual(self.hub.grants, {})

    async def test_a_window_too_short_for_the_solver_sends_no_paid_task(self):
        original = deepcopy(self.route)
        session = self.session(self.solver.timeout + 79)
        with self.assertRaisesRegex(SolverError, '^managed_session_too_short$'):
            await session.open_async()
        self.assertIsInstance(session._managed, ManagedSession)
        self.assertTrue(session._managed.closed)
        # The page was checked on the route's exit IP before and after; the solver never ran.
        self.assertEqual(self.adapter.resource_ip_calls, 2)
        self.assertEqual(self.adapter.native_ip_calls, 0)
        self.solver.solve.assert_not_called()
        self.assertEqual(session.challenge_status,
                         {'started': True, 'attempted': False, 'solver_ready': False})
        self.assert_borrowed_intact(original)

    async def test_the_window_is_not_reset_when_the_native_child_is_created_later(self):
        original = deepcopy(self.route)
        self.adapter.options_delay = 25
        session = self.session(120)
        with self.assertRaisesRegex(SolverError, '^managed_session_too_short$'):
            await session.open_async()
        self.assertEqual(session._deadline, 1120)
        self.assertEqual(session._managed._budget_deadline, 1120)
        self.assertEqual(session._managed.deadline, 1120)
        self.assertEqual(self.adapter.native_ip_calls, 0)
        self.solver.solve.assert_not_called()
        self.assert_borrowed_intact(original)

    async def test_native_callback_delay_consumes_the_window_before_submission(self):
        original = deepcopy(self.route)
        self.adapter.native_ip_delay = 25
        session = self.session(120)
        with self.assertRaisesRegex(SolverError, '^managed_session_too_short$'):
            await session.open_async()
        self.assertEqual(self.adapter.native_ip_calls, 1)
        self.solver.solve.assert_not_called()
        self.assertEqual(session._managed.deadline, session._deadline)
        self.assertTrue(session._managed.closed)
        self.assertEqual(session.challenge_status,
                         {'started': True, 'attempted': False, 'solver_ready': False})
        self.assert_borrowed_intact(original)

    async def test_success_keeps_native_deadline_within_the_window_and_status_after_close(self):
        original = deepcopy(self.route)
        self.adapter.options_delay = 25
        self.adapter.native_ip_delay = 5
        session = self.session(220)
        await session.open_async()
        child = session._managed
        self.assertIsInstance(child, ManagedSession)
        self.assertTrue(session.status['ready'])
        self.assertEqual(child._budget_deadline, 1220)
        self.assertLessEqual(child.deadline, 1220)
        self.assertLessEqual(session._deadline, child.deadline)
        self.solver.solve.assert_called_once_with(self.adapter.target_url,
                                                   self.hub.granted[0]['external_proxy_url'])
        self.assertEqual(self.hub.granted[0]['route'], self.route['id'])
        status = {'started': True, 'attempted': True, 'solver_ready': True}
        self.assertEqual(session.challenge_status, status)
        await session.close_async()
        self.assertTrue(child.closed)
        self.assertEqual(session.challenge_status, status)
        self.assert_borrowed_intact(original)

    async def test_unknown_paid_outcome_keeps_native_attempt_fact_after_cleanup(self):
        original = deepcopy(self.route)
        self.solver.solve.side_effect = SolverUnsettled('solver_control_result_unknown')
        session = self.session(220)
        with self.assertRaises(SolverUnsettled):
            await session.open_async()
        self.assertTrue(session._managed.closed)
        self.assertFalse(session.status['ready'])
        self.assertEqual(session.challenge_status,
                         {'started': True, 'attempted': True, 'solver_ready': False})
        self.solver.solve.assert_called_once()
        self.assert_borrowed_intact(original)

    async def test_solver_ready_is_retained_when_target_rejects_after_application(self):
        original = deepcopy(self.route)
        self.adapter.reject_after_apply = True
        session = self.session(220)
        with self.assertRaisesRegex(ResourceSessionError, '^resource_solution_rejected$') as raised:
            await session.open_async()
        self.assertEqual(set(raised.exception.rejection), {'reason', 'status'})
        self.assertTrue(session._managed.closed)
        self.assertFalse(session.status['ready'])
        self.assertEqual(session.challenge_status,
                         {'started': True, 'attempted': True, 'solver_ready': True})
        self.solver.solve.assert_called_once()
        self.assert_borrowed_intact(original)

if __name__ == '__main__':
    unittest.main()
