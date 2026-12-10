"""Shared selection and adapter lifecycle. No accounts, network or paid tasks."""
import asyncio
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from request_gateway import create_solver, session_domains, solver_credentials_present
from request_gateway.human_emulator.session import ManagedSession
from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway import CaptchaAISolver, ImpulseSolver
from request_gateway.session_manager.solving import WORKFLOW

from tests.unit.human_emulator.test_session import GRANT_URL, fake_grants, http_for, route, solver


class SelectionTests(unittest.TestCase):
    def setUp(self):
        # Registration-order defaults: the live service-defaults.json is an operator choice.
        import tempfile
        from pathlib import Path
        from request_gateway.human_emulator import catalog
        defaults = patch.object(catalog, 'SERVICE_DEFAULTS', Path(tempfile.gettempdir()) / 'no-service-defaults.json')
        defaults.start()
        self.addCleanup(defaults.stop)

    def test_known_targets_choose_service_key_and_domains_together(self):
        for target, implementation, service in (
                ('upwork', CaptchaAISolver, 'captcha_ai'),
                ('https://www.fiverr.com/search', ImpulseSolver, 'the_impulse')):
            with self.subTest(target=target), patch(
                    'request_gateway.human_emulator.workflow.credentials.load', return_value='fixture') as load:
                result = create_solver(target, session=Mock())
                self.assertIs(type(result), implementation)
                load.assert_called_once_with(service)
                self.assertEqual(result.domains, implementation.domains)
                self.assertEqual(set(session_domains(result.domains, solver=result)),
                    set((*implementation.domains, 'api.ipify.org', *implementation.proxy_domains)))

    def test_generic_explicit_type_is_instance_scoped_and_allowlisted(self):
        original = CaptchaAISolver.domains
        with patch('request_gateway.human_emulator.workflow.credentials.load', return_value='fixture'):
            result = create_solver('https://demo.example/path', challenge_type='cloudflare',
                                   allowed_domains=['demo.example'], session=Mock())
        self.assertEqual(result.domains, ('demo.example',))
        self.assertEqual(result.proxy_domains, ('challenges.cloudflare.com',))
        self.assertEqual(CaptchaAISolver.domains, original)
        self.assertEqual(session_domains(['demo.example'], solve_challenges=True),
                         ('demo.example', 'api.ipify.org', 'challenges.cloudflare.com'))

    def test_unsupported_or_unbounded_tasks_fail_before_key_access(self):
        cases = (
            ('demo.example', {}),
            ('demo.example', {'challenge_type': 'cloudflare'}),
            ('demo.example', {'challenge_type': 'perimeterx', 'allowed_domains': ['demo.example']}),
            ('demo.example', {'challenge_type': 'cloudflare', 'allowed_domains': ['other.example']}),
            ('https://trends.google.com/', {'challenge_type': 'cloudflare', 'allowed_domains': ['google.com']}),
            ('https://trends.google.com/', {}),
            ('http://www.upwork.com/', {}),
            ('https://user:password@www.upwork.com/', {}),
            (None, {}),
        )
        with patch('request_gateway.human_emulator.workflow.credentials.load') as load:
            for target, options in cases:
                with self.subTest(target=target, options=options), self.assertRaises(SolverError):
                    create_solver(target, **options)
            load.assert_not_called()

    def test_domain_preparation_keeps_proxy_only_and_target_boundaries(self):
        self.assertEqual(session_domains(['upwork.com']), ('upwork.com',))
        upwork = set(session_domains(['www.upwork.com'], solve_challenges=True))
        fiverr = set(session_domains(['www.fiverr.com'], solve_challenges=True))
        self.assertIn('assets.static-upwork.com', upwork)
        self.assertNotIn('px-cdn.net', upwork)
        self.assertIn('px-cdn.net', fiverr)
        self.assertNotIn('transcend-cdn.com', fiverr)
        with self.assertRaises(SolverError):
            session_domains(['https://upwork.com/'])

    def test_configuration_presence_never_loads_credentials(self):
        with patch.dict('os.environ', {'CAPTCHAAI_API_KEY': 'fixture'}, clear=True), patch(
                'request_gateway.human_emulator.workflow.credentials.load') as load:
            self.assertEqual(solver_credentials_present(), {'captcha_ai': True, 'the_impulse': False, 'capsolver': False, 'capzy': False})
            load.assert_not_called()


    def test_fiverr_captcha_observed_perimeterx_assets_are_scoped_to_fiverr(self):
        hosts = ('client.perimeterx.net', 'collector-pxk3bezzfo.perimeterx.net')
        fiverr = session_domains(('www.fiverr.com',), solve_challenges=True)
        upwork = session_domains(('www.upwork.com',), solve_challenges=True)
        for host in hosts:
            self.assertIn(host, fiverr)
            self.assertNotIn(host, upwork)
        self.assertNotIn('perimeterx.net', fiverr)
        # Fiverr's script host is allowed since 01.12.2026: solvers' browsers load it.
        self.assertIn('npm-assets.fiverrcdn.com', fiverr)

    def test_fiverr_solver_grant_admits_every_host_refused_on_30_november(self):
        """Hosts from vpn_hub/state/refused-destinations.jsonl, checked as the Hub checks them."""
        refused = ('collector-pxk3bezzfo.px-cloud.net', 'collector-pxk3bezzfo.px-client.net',
                   'client.px-cloud.net', 'js.px-cloud.net', 'ift.px-cloud.net',
                   'fst-ec.perimeterx.net', 'collector-a.perimeterx.net', 'relay.fiverr.com',
                   'collector-a.px-cloud.net', 'ipinfo.io', 'client.wra-api.net', 'crcldu.com')
        granted = session_domains(('www.fiverr.com',), solve_challenges=True)
        for host in refused:
            with self.subTest(host=host):
                self.assertTrue(any(host == item or host.endswith('.' + item) for item in granted))
        # The client's own target list is not widened: fiverr.com is a solver asset.
        with patch('request_gateway.human_emulator.workflow.credentials.load', return_value='fixture'):
            result = create_solver('https://www.fiverr.com/', allowed_domains=['www.fiverr.com'],
                                   session=Mock())
        self.assertEqual(result.domains, ('www.fiverr.com',))
        self.assertIn('fiverr.com', result.proxy_domains)
        self.assertNotIn('fiverr.com', session_domains(('www.upwork.com',), solve_challenges=True))


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def managed(self, **options):
        self.route, self.solver = route(), solver()
        self.grants = fake_grants()
        self.observe = AsyncMock(return_value='8.8.8.8')
        self.apply = AsyncMock(return_value={'applied': True})
        return ManagedSession(self.solver, workflow=WORKFLOW, grants=self.grants, route=self.route,
            observe_ip=self.observe, apply_solution=self.apply, **options)

    async def test_async_browser_callbacks_share_route_and_bound_result(self):
        session = self.managed()
        self.solver.solve.return_value['private_extra'] = 'must not reach browser'
        result = await session.solve_async('https://upwork.com/')
        session.close()
        self.assertEqual(self.observe.await_count, 2)
        self.apply.assert_awaited_once_with('https://upwork.com/', result)
        self.assertNotIn('private_extra', result)
        self.assertTrue(session.ready)
        self.assertTrue(session.applied)
        self.assertLess(session.deadline, time.monotonic()+111)
        self.solver.solve.assert_called_once_with('https://upwork.com/', GRANT_URL)
        self.grants.revoke.assert_called_once_with('g1')

    async def test_ip_changes_block_submission_or_application(self):
        for after in (False, True):
            session = self.managed()
            self.observe.side_effect = ['8.8.8.8', '8.8.4.4'] if after else ['8.8.4.4']
            with self.subTest(after=after), self.assertRaisesRegex(SolverError, 'ip_changed'):
                await session.solve_async('https://upwork.com/')
            self.assertEqual(self.solver.solve.call_count, int(after))
            self.apply.assert_not_called()

    async def test_invalid_token_result_is_never_applied(self):
        session = self.managed()
        self.solver.solve.return_value = {'token': 'recaptcha-result', 'expires_in': 120}
        with self.assertRaisesRegex(SolverError, 'solution_invalid'):
            await session.solve_async('https://upwork.com/')
        self.apply.assert_not_called()
        self.grants.revoke.assert_called_once_with('g1')

    async def test_application_ack_and_expiry_are_enforced(self):
        now = [0]
        session = self.managed(clock=lambda: now[0])
        async def expire(*args):
            now[0] = 111
            return {'applied': True}
        session._apply_callback = expire
        with self.assertRaisesRegex(SolverError, 'expired'):
            await session.solve_async('https://upwork.com/')
        self.assertFalse(session.applied)
        session = self.managed()
        self.apply.return_value = {'applied': False}
        with self.assertRaisesRegex(SolverError, 'application_failed'):
            await session.solve_async('https://upwork.com/')
        session = self.managed()
        self.apply.side_effect = RuntimeError('http://private:secret@example.test')
        with self.assertRaisesRegex(SolverError, '^managed_solution_application_failed$'):
            await session.solve_async('https://upwork.com/')

    async def test_unknown_paid_outcome_does_not_retry(self):
        session = self.managed()
        self.solver.solve.side_effect = SolverUnsettled('solver_control_result_unknown')
        with self.assertRaises(SolverUnsettled):
            await session.solve_async('https://upwork.com/')
        with self.assertRaises(SolverError):
            await session.solve_async('https://upwork.com/')
        self.solver.solve.assert_called_once()
        self.grants.revoke.assert_called_once_with('g1')

    async def test_cancellation_keeps_the_grant_until_submission_finishes(self):
        session = self.managed()
        started, finished = threading.Event(), threading.Event()
        result = self.solver.solve.return_value
        def blocking(*args):
            started.set()
            if not finished.wait(5):
                raise AssertionError('test worker timed out')
            return result
        self.solver.solve.side_effect = blocking
        task = asyncio.create_task(session.solve_async('https://upwork.com/'))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            with self.assertRaisesRegex(SolverError, 'solve_in_progress'):
                await session.solve_async('https://upwork.com/')
                task.cancel()
            # One turn of the loop each, no real clock: the solve waits in its thread.
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.grants.revoke.assert_not_called()
        finally:
            finished.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.solver.solve.assert_called_once()
        self.apply.assert_not_called()
        self.grants.revoke.assert_called_once_with('g1')


class TargetAndPlainCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_target_selects_key_domains_and_solver_without_consumer_mapping(self):
        value, grants = route(), fake_grants()
        with patch('request_gateway.human_emulator.workflow.credentials.load', return_value='fixture') as load, patch(
                'request_gateway.session_manager.solving.CaptchaAISolver.solve', return_value=
                dict(cookies={'cf_clearance': 'fixture'}, user_agent='Fixture', expires_in=120)) as submit:
            session = ManagedSession(target='https://upwork.com/', workflow=WORKFLOW, grants=grants, route=value,
                                     http=http_for(value))
            await session.solve_async('https://upwork.com/')
            self.assertTrue(session.applied)
            session.close()
            load.assert_called_once_with('captcha_ai')
            submit.assert_called_once_with('https://upwork.com/', GRANT_URL)
        # The grant carries the solver's own domains with the target's.
        granted = set(grants.grant.call_args.args[1])
        self.assertLessEqual({'www.upwork.com', 'assets.static-upwork.com', 'transcend-cdn.com'}, granted)
        grants.revoke.assert_called_once_with('g1')

    async def test_plain_callbacks_use_same_contract_without_http(self):
        value, api = route(), solver()
        observe, apply = Mock(return_value='8.8.8.8'), Mock(return_value={'applied': True})
        session = ManagedSession(api, workflow=WORKFLOW, grants=fake_grants(), route=value, observe_ip=observe,
                                 apply_solution=apply)
        await session.solve_async('https://upwork.com/')
        self.assertTrue(session.applied)
        self.assertIsNone(session.http)
        session.close()
        self.assertEqual(observe.call_count, 2)
        apply.assert_called_once()
