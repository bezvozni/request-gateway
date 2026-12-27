"""A re-solve opens a new session on the route and context the session already has.

The service's re-solve hands the old session's route and context to a new
ResourceSession: a challenge on the client's URL is solved there once, and the borrowed
context stays the old session's.
"""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from opentelemetry.trace import StatusCode

from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway.session_manager.resource_session import ResourceSession, ResourceSessionError

from tests.support.telemetry import spans
from tests.unit.session_manager.test_resource_session import Clock, FakeAdapter, FakeHub


class ResolveChallengeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.hub = FakeHub(self.clock)
        self.adapter = FakeAdapter(self.clock)
        self.route = self.hub.next(domains=self.adapter.domains)
        self.context = self.adapter.open_context(self.route)   # the old session's
        self.created, self.submissions = [], []

    def session(self, **options):
        values = dict(adapter=self.adapter, hub=self.hub, route=self.route, context=self.context,
                      clock=self.clock, wall_clock=self.clock, solve_challenges=True)
        values.update(options)
        session = ResourceSession('fixture-resource', **values)
        self.addAsyncCleanup(session.close_async)
        return session

    def managed(self, on_submit=None, *, accept_after_solve=True):
        fixture = self

        class Managed:
            def __init__(self, **options):
                fixture.created.append(options)
                self.clock = options['clock']
                self.deadline = self.clock()+40
                self.attempted = False
                self.ready = False
                self.closed = False

            def open(self):
                return self

            def close(self):
                self.closed = True

            async def solve_async(self, url):
                self.attempted = True
                fixture.submissions.append(url)
                if on_submit is not None:
                    result = on_submit()
                    if asyncio.iscoroutine(result):
                        await result
                fixture.adapter.accepted = accept_after_solve
                self.ready = True
        return Managed

    async def test_the_solve_uses_the_borrowed_route_and_context_and_leaves_them(self):
        route = deepcopy(self.route)
        self.adapter.accepted = False
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed()):
            session = await self.session().open_async()
            self.assertIs(session.context, self.context)
            self.assertEqual(session.route, route)
            self.assertTrue(session.status['ready'])
            self.assertLessEqual(session.status['expires_at'], self.clock()+40)
            self.assertEqual(self.created[0]['route'], route)
            self.assertIs(self.created[0]['http'], self.context)
            await session.close_async()
        self.assertEqual(self.submissions, [self.adapter.target_url])
        self.assertEqual(len(self.hub.asked), 1)
        self.assertFalse(self.context['closed'])

    async def test_an_accepted_target_needs_no_paid_submission(self):
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed()):
            session = await self.session().open_async()
            self.assertTrue(session.status['ready'])
        self.assertFalse(self.submissions)
        self.assertFalse(self.created)

    async def test_a_site_without_a_solver_rejects_the_challenge_without_submitting(self):
        self.adapter.accepted = False
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed()):
            with self.assertRaisesRegex(ResourceSessionError, '^resource_target_rejected$'):
                await self.session(solve_challenges=False).open_async()
        self.assertFalse(self.submissions)

    async def test_wrong_resource_challenge_does_not_submit(self):
        self.adapter.accepted, self.adapter.resource = False, 'another-resource'
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed()):
            session = self.session()
            with self.assertRaises(ResourceSessionError):
                await session.open_async()
        self.assertFalse(self.submissions)
        self.assertFalse(session.status['ready'])

    async def test_expired_or_malformed_challenge_deadline_does_not_submit(self):
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed()):
            for expiry in (self.clock()-1, float('nan')):
                with self.subTest(expiry=expiry):
                    self.adapter.accepted, self.adapter.expiry = False, expiry
                    with self.assertRaises(ResourceSessionError):
                        await self.session().open_async()
        self.assertFalse(self.submissions)

    async def test_solver_output_without_target_acceptance_never_returns_ready(self):
        self.adapter.accepted = False
        with patch('request_gateway.human_emulator.session.ManagedSession',
                   self.managed(accept_after_solve=False)):
            session = self.session(context=None)
            with self.assertRaises(ResourceSessionError):
                await session.open_async()
        self.assertEqual(len(self.submissions), 1)
        self.assertFalse(session.status['ready'])
        self.assertTrue(self.adapter.opened[-1]['closed'])

    async def test_an_unknown_outcome_propagates_and_is_never_sent_again(self):
        unsettled = SolverUnsettled('fixture_unsettled')

        def submit():
            raise unsettled
        self.adapter.accepted = False
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed(submit)):
            session = self.session()
            with self.assertRaises(SolverUnsettled) as caught:
                await session.open_async()
            self.assertIs(caught.exception, unsettled)
            with self.assertRaises(ResourceSessionError):
                await session.open_async()
        self.assertEqual(len(self.submissions), 1)
        self.assertEqual(session.challenge_status['started'], True)
        self.assertFalse(self.context['closed'])

    async def test_ip_change_after_solver_prevents_readiness(self):
        def submit():
            self.adapter.address = '1.1.1.1'
        self.adapter.accepted = False
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed(submit)):
            session = self.session()
            with self.assertRaises(ResourceSessionError):
                await session.open_async()
        self.assertFalse(session.status['ready'])

    async def test_the_solve_runs_on_the_owning_loop(self):
        loop = asyncio.get_running_loop()
        observed = []

        async def submit():
            observed.append(asyncio.get_running_loop())
        self.adapter.accepted = False
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed(submit)):
            session = await self.session().open_async()
            self.assertIs(session.context, self.context)
        self.assertEqual(observed, [loop])
        self.assertEqual(len(self.submissions), 1)

    async def test_cancelled_solve_waits_for_submitted_work_then_cleans_up(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def submit():
            started.set()
            await finish.wait()
        self.adapter.accepted = False
        with patch('request_gateway.human_emulator.session.ManagedSession', self.managed(submit)):
            session = self.session(context=None)
            task = asyncio.create_task(session.open_async())
            try:
                await asyncio.wait_for(started.wait(), 2)
                context = self.adapter.opened[-1]
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(context['closed'])
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                finish.set()
        self.assertTrue(context['closed'])
        self.assertEqual(len(self.submissions), 1)


class SolveTelemetryTests(unittest.IsolatedAsyncioTestCase):
    """A solve is the span ``challenge solve`` and leaves a report the service counts (D-156)."""

    # The same route, context and fake managed session as the re-solve tests.
    setUp, session, managed = ResolveChallengeTests.setUp, ResolveChallengeTests.session, ResolveChallengeTests.managed

    def solving(self, on_submit=None):
        base = self.managed(on_submit)

        class Managed(base):
            solver = SimpleNamespace(service='capzy', challenge_type='perimeterx')
        return Managed

    def solve_span(self):
        found = [span for span in spans().get_finished_spans() if span.name == 'challenge solve']
        self.assertEqual(len(found), 1)
        return found[0]

    async def test_a_solve_reports_its_service_kind_time_and_outcome(self):
        spans().clear()
        self.adapter.accepted = False

        def submit():
            self.clock.now += 7
        with patch('request_gateway.human_emulator.session.ManagedSession', self.solving(submit)):
            session = await self.session().open_async()
        self.assertEqual(session.solve, {'service': 'capzy', 'kind': 'perimeterx', 'seconds': 7.0,
                                         'outcome': 'done', 'error': None})
        span = self.solve_span()
        self.assertEqual({name: span.attributes[name] for name in (
            'gateway.site', 'gateway.solver', 'gateway.captcha.kind', 'gateway.outcome')},
            {'gateway.site': 'fixture-resource', 'gateway.solver': 'capzy', 'gateway.captcha.kind': 'perimeterx',
             'gateway.outcome': 'done'})

    async def test_a_failed_solve_reports_its_code(self):
        spans().clear()
        self.adapter.accepted = False

        def submit():
            raise SolverUnsettled('capzy_task_failed')
        session = self.session()
        with patch('request_gateway.human_emulator.session.ManagedSession', self.solving(submit)):
            with self.assertRaises(Exception):
                await session.open_async()
        self.assertEqual((session.solve['outcome'], session.solve['error']), ('failed', 'capzy_task_failed'))
        span = self.solve_span()
        self.assertEqual((span.attributes['gateway.outcome'], span.attributes['error.type']),
                         ('failed', 'capzy_task_failed'))
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    async def test_a_refused_solve_reports_the_services_own_code_from_a_closed_list(self):
        for vendor, reported in (('ERROR_ZERO_BALANCE', 'ERROR_ZERO_BALANCE'), ('ERROR_NEW_ONE', 'other')):
            with self.subTest(vendor):
                spans().clear()
                self.adapter.accepted = False

                def submit():
                    raise SolverError('capzy_task_rejected', provider_error=vendor)
                session = self.session()
                with patch('request_gateway.human_emulator.session.ManagedSession', self.solving(submit)):
                    with self.assertRaises(Exception):
                        await session.open_async()
                self.assertEqual(session.solve['provider_error'], reported)
                self.assertEqual(self.solve_span().attributes['gateway.captcha.provider_error'], reported)

    async def test_no_solve_no_report(self):
        with patch('request_gateway.human_emulator.session.ManagedSession', self.solving()):
            session = await self.session().open_async()
        self.assertIsNone(session.solve)


if __name__ == '__main__':
    unittest.main()
