"""Fake CapSolver control API: no network, paid tasks or real credentials."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import request_gateway as api_module
from request_gateway.human_emulator import workflow
from request_gateway.human_emulator import catalog
from request_gateway.human_emulator.errors import SolverError, SolverUnsettled, reported_provider_error
from request_gateway.session_manager.solving import bound

from tests.unit.human_emulator.test_solvers import Clock, Response, Session
CapSolverUpworkSolver = bound('upwork', 'capsolver')
FreelancehuntCapSolverSolver = bound('freelancehunt', 'capsolver')


class CapSolverTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='capsolver-test-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'parallel' / 'slot-0.json'
        self.clock = Clock()
        self.proxy = 'http://fake-user:fake-password@proxy.example:8080'
        self.key = 'fake-secret-key'

    def make(self, session, cls=CapSolverUpworkSolver, timeout=240):
        return cls(self.key, session=session, state_dir=self.root, timeout=timeout,
                   clock=self.clock, sleep=self.clock.sleep)

    def test_creates_one_task_and_polls_until_ready(self):
        """One task, solved as our own client: the task carries our User-Agent (D-120)."""
        ready = Response({'errorId': 0, 'taskId': 't-1', 'status': 'ready', 'solution': {
            'cookies': {'cf_clearance': 'fake-clearance', 'other': 'x'}, 'token': 'fake-clearance',
            'userAgent': 'Test UA'}})
        api = Session([Response({'errorId': 0, 'taskId': 't-1'}),
                       Response({'errorId': 0, 'taskId': 't-1', 'status': 'processing'}), ready])
        result = self.make(api).solve('https://www.upwork.com/jobs/~1', self.proxy)
        self.assertEqual(result['cookies'], {'cf_clearance': 'fake-clearance'})
        self.assertEqual(result['user_agent'], 'Test UA')
        urls = [call[1] for call in api.calls]
        self.assertEqual(urls, ['https://api.capsolver.com/createTask',
                                'https://api.capsolver.com/getTaskResult',
                                'https://api.capsolver.com/getTaskResult'])
        task = api.calls[0][2]['json']['task']
        from request_gateway.human_emulator.common import client_user_agent
        # The solver is asked to solve as our own curl_cffi Chrome client.
        self.assertEqual(task, {'type': 'AntiCloudflareTask', 'websiteURL': 'https://www.upwork.com/jobs/~1',
                                'proxy': 'http://fake-user:fake-password@proxy.example:8080',
                                'userAgent': client_user_agent()})
        self.assertEqual(api.calls[1][2]['json'], {'clientKey': self.key, 'taskId': 't-1'})
        self.assertTrue(all(call[2]['allow_redirects'] is False for call in api.calls))
        state = self.path.read_text()
        self.assertEqual(json.loads(state)['status'], 'terminal')
        for secret in (self.key, self.proxy, 'fake-clearance', 'Test UA'):
            self.assertNotIn(secret, state)

    def test_cookie_list_and_token_only_solutions(self):
        for solution in ({'cookies': [{'name': 'cf_clearance', 'value': 'v'}], 'userAgent': 'UA'},
                         {'token': 'v', 'userAgent': 'UA'}):
            with self.subTest(solution=solution):
                api = Session([Response({'errorId': 0, 'taskId': 't-2', 'status': 'ready',
                                         'solution': solution})])
                result = self.make(api).solve('https://www.upwork.com/', self.proxy)
                self.assertEqual(result['cookies'], {'cf_clearance': 'v'})

    def test_unsolvable_is_terminal_without_retry(self):
        api = Session([Response({'errorId': 0, 'taskId': 't-3'}),
                       Response({'errorId': 1, 'errorCode': 'ERROR_CAPTCHA_UNSOLVABLE',
                                 'errorDescription': 'leak ' + self.key, 'status': 'failed'})])
        with self.assertRaisesRegex(SolverError, 'capsolver_task_rejected') as error:
            self.make(api, FreelancehuntCapSolverSolver).solve('https://freelancehunt.com/projects', self.proxy)
        self.assertEqual(error.exception.provider_error, 'ERROR_CAPTCHA_UNSOLVABLE')
        self.assertNotIsInstance(error.exception, SolverUnsettled)
        self.assertEqual(len(api.calls), 2)
        state = json.loads(self.path.read_text())
        self.assertEqual((state['outcome'], state['task_id']), ('provider_rejected', 't-3'))
        self.assertNotIn(self.key, self.path.read_text())

    def test_a_failed_solve_is_a_known_result(self):
        api = Session([Response({'errorId': 0, 'taskId': 't-6'}),
                       Response({'errorId': 1, 'errorCode': 'ERROR_CAPTCHA_SOLVE_FAILED', 'status': 'failed'})])
        with self.assertRaisesRegex(SolverError, '^capsolver_task_rejected$') as error:
            self.make(api).solve('https://www.upwork.com/', self.proxy)
        self.assertNotIsInstance(error.exception, SolverUnsettled)
        self.assertEqual(reported_provider_error(error.exception), 'ERROR_CAPTCHA_SOLVE_FAILED')
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(json.loads(self.path.read_text())['outcome'], 'provider_rejected')

    def test_rejected_creation_with_http_400_body_is_not_a_paid_unknown(self):
        api = Session([Response({'errorId': 1, 'errorCode': 'ERROR_ZERO_BALANCE'}, status=400)])
        with self.assertRaisesRegex(SolverError, 'capsolver_task_rejected') as error:
            self.make(api).solve('https://www.upwork.com/', self.proxy)
        self.assertNotIsInstance(error.exception, SolverUnsettled)
        self.assertEqual(json.loads(self.path.read_text())['provider_error'], 'ERROR_ZERO_BALANCE')

    def test_unknown_creation_error_stays_unsettled(self):
        api = Session([Response({'errorId': 1, 'errorCode': 'ERROR_SOMETHING_NEW'})])
        with self.assertRaises(SolverUnsettled):
            self.make(api).solve('https://www.upwork.com/', self.proxy)
        state = json.loads(self.path.read_text())
        self.assertEqual((state['status'], state['provider_error']), ('submitting', 'ERROR_SOMETHING_NEW'))

    def test_unknown_result_error_stays_unsettled_and_its_code_is_kept(self):
        api = Session([Response({'errorId': 0, 'taskId': 't-5'}),
                       Response({'errorId': 1, 'errorCode': 'ERROR_TASK_NOT_FOUND',
                                 'errorDescription': 'leak ' + self.key}, status=400)])
        with self.assertRaisesRegex(SolverUnsettled, '^capsolver_response_unrecognized$') as error:
            self.make(api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(reported_provider_error(error.exception), 'ERROR_TASK_NOT_FOUND')
        self.assertEqual(len(api.calls), 2)
        state = json.loads(self.path.read_text())
        self.assertEqual((state['status'], state['task_id'], state['provider_error']),
                         ('pending', 't-5', 'ERROR_TASK_NOT_FOUND'))
        self.assertNotIn(self.key, self.path.read_text())

    def test_submission_timeout_is_not_replayed(self):
        api = Session([TimeoutError(self.key)])
        with self.assertRaises(SolverUnsettled) as error:
            self.make(api).solve('https://www.upwork.com/', self.proxy)
        self.assertNotIn(self.key, str(error.exception))
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(json.loads(self.path.read_text())['status'], 'submitting')

    def test_poll_connection_error_is_retried_not_resubmitted(self):
        api = Session([Response({'errorId': 0, 'taskId': 't-4'}), ConnectionError(),
                       Response({'errorId': 0, 'taskId': 't-4', 'status': 'ready',
                                 'solution': {'cookies': {'cf_clearance': 'v'}, 'userAgent': 'UA'}})])
        result = self.make(api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(result['cookies'], {'cf_clearance': 'v'})
        self.assertEqual([call[1].rsplit('/', 1)[1] for call in api.calls],
                         ['createTask', 'getTaskResult', 'getTaskResult'])

    def test_short_window_sends_nothing(self):
        api = Session()
        with self.assertRaises(SolverError):
            self.make(api, timeout=40).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(api.calls, [])

    def test_wrong_domain_rejected_before_submission(self):
        api = Session()
        with self.assertRaises(SolverError):
            self.make(api).solve('https://freelancehunt.com/', self.proxy)
        self.assertEqual(api.calls, [])


class CapSolverSelectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='capsolver-defaults-')
        self.addCleanup(directory.cleanup)
        self.defaults = Path(directory.name) / 'service-defaults.json'

    def create(self, target, **options):
        with patch.object(catalog, 'SERVICE_DEFAULTS', self.defaults), patch.object(
                workflow.credentials, 'load', return_value='fixture') as load:
            solver = api_module.create_solver(target, session=Mock(), **options)
        return solver, load

    def test_captchaai_remains_default_without_configuration(self):
        solver, load = self.create('https://freelancehunt.com/', challenge_type='cloudflare',
                                   allowed_domains=('freelancehunt.com',))
        self.assertEqual(solver.service, 'captcha_ai')
        load.assert_called_once_with('captcha_ai')

    def test_resource_default_switches_only_that_resource(self):
        self.defaults.write_text(json.dumps({'freelancehunt': 'capsolver'}), encoding='utf-8')
        fh, load = self.create('https://freelancehunt.com/', challenge_type='cloudflare',
                               allowed_domains=('freelancehunt.com',))
        self.assertIs(type(fh), FreelancehuntCapSolverSolver)
        load.assert_called_once_with('capsolver')
        upwork, _ = self.create('upwork')
        self.assertEqual(upwork.service, 'captcha_ai')
        explicit, _ = self.create('https://freelancehunt.com/', challenge_type='cloudflare',
                                  allowed_domains=('freelancehunt.com',), service='captcha_ai')
        self.assertEqual(explicit.service, 'captcha_ai')

    def test_unknown_or_broken_default_falls_back(self):
        for content in ('{"freelancehunt": "nope"}', 'not json', '[]'):
            with self.subTest(content=content):
                self.defaults.write_text(content, encoding='utf-8')
                solver, _ = self.create('https://freelancehunt.com/', challenge_type='cloudflare',
                                        allowed_domains=('freelancehunt.com',))
                self.assertEqual(solver.service, 'captcha_ai')


if __name__ == '__main__':
    unittest.main()
