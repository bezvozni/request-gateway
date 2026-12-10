"""Fake Capzy control API: no network, paid tasks or real credentials."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import request_gateway as api_module
from request_gateway.human_emulator import catalog, workflow
from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway.human_emulator.common import client_user_agent
from request_gateway.session_manager.solving import bound

from tests.unit.human_emulator.test_solvers import Clock, Response, Session
CapzyFiverrSolver = bound('fiverr', 'capzy')

TARGET = 'https://www.fiverr.com/categories/video-animation/video-editing?page=1'


class CapzyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='capzy-test-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'parallel' / 'slot-0.json'
        self.clock = Clock()
        self.proxy = 'http://lease-id:fake%40password@proxy.example:8080'
        self.key = 'capzy_fake-secret-key'

    def make(self, session, timeout=240):
        return CapzyFiverrSolver(self.key, session=session, state_dir=self.root, timeout=timeout,
                                 clock=self.clock, sleep=self.clock.sleep)

    def test_one_task_with_our_proxy_and_ua_returns_every_px_cookie(self):
        ready = Response({'errorId': 0, 'status': 'ready', 'solution': {
            'token': 'px3-value', 'userAgent': 'Solver UA',
            'cookies': [{'name': '_px3', 'value': 'px3-value', 'domain': '.fiverr.com', 'path': '/'},
                        {'name': '_pxvid', 'value': 'vid-value', 'domain': '.fiverr.com', 'path': '/'}]}})
        api = Session([Response({'errorId': 0, 'taskId': 'df944101-64ac-468d-bc9f-41baecc3b8ca',
                                 'status': 'processing'}),
                       Response({'errorId': 0, 'status': 'processing'}), ready])
        result = self.make(api).solve(TARGET, self.proxy)
        self.assertEqual(result['cookies'], {'_px3': 'px3-value', '_pxvid': 'vid-value'})
        self.assertEqual(result['user_agent'], 'Solver UA')
        self.assertEqual([call[1] for call in api.calls], ['https://api.capzy.ai/createTask',
                         'https://api.capzy.ai/getTaskResult', 'https://api.capzy.ai/getTaskResult'])
        body = api.calls[0][2]['json']
        self.assertEqual(body['clientKey'], self.key)
        # Separate proxy fields, credentials unquoted, the lease's own exit.
        self.assertEqual(body['task'], {'type': 'AntiPerimeterXTask', 'websiteURL': TARGET,
                                        'proxyType': 'http', 'proxyAddress': 'proxy.example',
                                        'proxyPort': 8080, 'proxyLogin': 'lease-id',
                                        'proxyPassword': 'fake@password',
                                        'userAgent': client_user_agent()})
        state = self.path.read_text()
        self.assertEqual(json.loads(state)['status'], 'terminal')
        for secret in (self.key, 'fake@password', 'px3-value', 'Solver UA'):
            self.assertNotIn(secret, state)

    def test_cookie_header_and_token_only_solutions(self):
        for solution, expected in (
                ({'cookie': '_pxvid=v1; _px3=p3; _pxhd=h', 'userAgent': 'UA'},
                 {'_pxvid': 'v1', '_px3': 'p3', '_pxhd': 'h'}),
                ({'token': 'p3', 'userAgent': 'UA'}, {'_px3': 'p3'})):
            with self.subTest(solution=solution):
                api = Session([Response({'errorId': 0, 'taskId': 't-2', 'status': 'ready',
                                         'solution': solution})])
                self.assertEqual(self.make(api).solve(TARGET, self.proxy)['cookies'], expected)

    def test_solution_without_user_agent_is_invalid(self):
        api = Session([Response({'errorId': 0, 'taskId': 't-3', 'status': 'ready',
                                 'solution': {'token': 'p3'}})])
        with self.assertRaisesRegex(SolverError, 'solver_solution_invalid'):
            self.make(api).solve(TARGET, self.proxy)

    def test_unsolvable_is_terminal_with_service_code(self):
        api = Session([Response({'errorId': 0, 'taskId': 't-4'}),
                       Response({'errorId': 1, 'errorCode': 'ERROR_CAPTCHA_UNSOLVABLE',
                                 'errorDescription': 'leak ' + self.key})])
        with self.assertRaisesRegex(SolverError, '^capzy_task_rejected$') as error:
            self.make(api).solve(TARGET, self.proxy)
        self.assertEqual(error.exception.provider_error, 'ERROR_CAPTCHA_UNSOLVABLE')
        self.assertNotIsInstance(error.exception, SolverUnsettled)
        self.assertEqual(len(api.calls), 2)
        self.assertNotIn(self.key, self.path.read_text())

    def test_rejected_creation_is_not_a_paid_unknown(self):
        for code in ('ERROR_ZERO_BALANCE', 'ERROR_NO_BALANCE', 'ERROR_INVALID_PARAMS'):
            with self.subTest(code=code):
                api = Session([Response({'errorId': 1, 'errorCode': code}, status=400)])
                with self.assertRaisesRegex(SolverError, '^capzy_task_rejected$') as error:
                    self.make(api).solve(TARGET, self.proxy)
                self.assertNotIsInstance(error.exception, SolverUnsettled)
                self.assertEqual(json.loads(self.path.read_text())['provider_error'], code)

    def test_submission_timeout_is_not_replayed(self):
        api = Session([TimeoutError(self.key)])
        with self.assertRaises(SolverUnsettled):
            self.make(api).solve(TARGET, self.proxy)
        self.assertEqual(len(api.calls), 1)

    def test_wrong_domain_rejected_before_submission(self):
        api = Session()
        with self.assertRaises(SolverError):
            self.make(api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(api.calls, [])


class CapzySelectionTests(unittest.TestCase):
    def create(self, target, **options):
        missing = Path(tempfile.gettempdir()) / 'no-service-defaults.json'
        with patch.object(catalog, 'SERVICE_DEFAULTS', missing), patch.object(
                workflow.credentials, 'load', return_value='fixture') as load:
            return api_module.create_solver(target, session=Mock(), **options), load

    def test_the_impulse_stays_default_and_capzy_is_explicit(self):
        """Capzy is chosen by name, and its own host joins the solve's grant (D-120)."""
        default, load = self.create('https://www.fiverr.com/')
        self.assertEqual(default.service, 'the_impulse')
        load.assert_called_once_with('the_impulse')
        capzy, load = self.create('https://www.fiverr.com/', service='capzy')
        self.assertIs(type(capzy), CapzyFiverrSolver)
        load.assert_called_once_with('capzy')
        # Same lease shape as The Impulse plus Capzy's own proxy check host.
        self.assertEqual(set(api_module.session_domains(capzy.domains, solver=capzy)),
                         set(api_module.session_domains(default.domains, solver=default)) | {'geoip.capzy.ai'})

    def test_capzy_is_not_offered_for_cloudflare_sites(self):
        with self.assertRaises(SolverError):
            self.create('upwork', service='capzy')


if __name__ == '__main__':
    unittest.main()
