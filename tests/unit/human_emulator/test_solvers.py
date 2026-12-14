"""Fake control APIs: no network, paid tasks or real credentials."""
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlsplit

from opentelemetry.trace import SpanKind

from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway import CaptchaAISolver, ImpulseSolver

from tests.support.telemetry import spans


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Response:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status
        self.closed = False

    def json(self):
        return self.payload

    def close(self):
        self.closed = True


class Session:
    def __init__(self, posts=(), gets=()):
        self.posts, self.gets = list(posts), list(gets)
        self.calls = []
        self.trust_env = True
        self.proxies = {'https': 'must-be-cleared'}

    def _call(self, method, url, kwargs, queue):
        self.calls.append((method, url, kwargs))
        value = queue.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def post(self, url, **kwargs):
        return self._call('post', url, kwargs, self.posts)

    def get(self, url, **kwargs):
        return self._call('get', url, kwargs, self.gets)


class SolverTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='solver-test-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'parallel' / 'slot-0.json'
        self.clock = Clock()
        self.proxy = 'http://fake-user:fake-password@proxy.example:8080'
        self.key = 'fake-secret-key'

    def make(self, cls, session, timeout=240):
        return cls(self.key, session=session, state_dir=self.root, timeout=timeout,
                   clock=self.clock, sleep=self.clock.sleep)

    def test_each_control_request_is_a_client_span_with_no_url_key_or_proxy(self):
        """CaptchaAI's polls carry the key in the query: a span names the host only (D-156)."""
        exporter = spans()
        exporter.clear()
        ready = Response({'status': 1, 'result': 'fake-clearance', 'user_agent': 'Test UA'})
        api = Session([Response({'status': 1, 'request': '12345'})], [ready])
        self.make(CaptchaAISolver, api).solve('https://www.upwork.com/jobs/~1', self.proxy)
        host = urlsplit(api.calls[0][1]).hostname
        made = exporter.get_finished_spans()
        self.assertEqual([(span.name, span.kind, dict(span.attributes)) for span in made], [
            (verb, SpanKind.CLIENT, {'http.request.method': verb, 'server.address': host,
                                     'gateway.solver': 'captcha_ai'}) for verb in ('POST', 'GET')])
        for secret in (self.key, 'fake-password', 'jobs/~1'):
            self.assertNotIn(secret, repr([(span.attributes, span.events) for span in made]))

    def test_captchaai_submits_once_and_polls_with_documented_fields(self):
        ready = Response({'status': 1, 'result': 'fake-clearance', 'user_agent': 'Test UA'})
        api = Session([Response({'status': 1, 'request': '12345'})],
                      [Response({'status': 0, 'request': 'CAPCHA_NOT_READY'}), ready])
        result = self.make(CaptchaAISolver, api).solve('https://www.upwork.com/jobs/~1', self.proxy)
        self.assertEqual(result['cookies'], {'cf_clearance': 'fake-clearance'})
        self.assertEqual(result['user_agent'], 'Test UA')
        self.assertEqual([c[0] for c in api.calls], ['post', 'get', 'get'])
        self.assertEqual(api.calls[0][2]['data']['method'], 'cloudflare_challenge')
        self.assertEqual(api.calls[0][2]['data']['proxy'], 'fake-user:fake-password@proxy.example:8080')
        self.assertEqual(api.calls[1][2]['params']['action'], 'get')
        self.assertFalse(api.trust_env)
        self.assertEqual(api.proxies, {})
        self.assertTrue(all(c[2]['allow_redirects'] is False for c in api.calls))
        self.assertTrue(ready.closed)
        self.assertEqual(json.loads(self.path.read_text())['status'], 'terminal')
        for secret in (self.key, self.proxy, 'fake-clearance', 'Test UA'):
            self.assertNotIn(secret, self.path.read_text())

    def test_managed_solver_can_load_observed_assets_without_expanding_target_domains(self):
        from request_gateway.human_emulator.session import ManagedSession
        from request_gateway.session_manager.solving import WORKFLOW
        from tests.unit.human_emulator.test_session import fake_grants, route as fixture_route

        route, grants = fixture_route(), fake_grants()
        domains = ('www.upwork.com', 'upwork.com')
        solver = self.make(CaptchaAISolver, Session())
        http = unittest.mock.Mock()
        http.trust_env = False
        http.proxies = dict.fromkeys(('http', 'https'), route['proxy_url'])
        session = ManagedSession(solver, workflow=WORKFLOW, domains=domains, grants=grants, route=route,
                                 http=http).open()
        self.addCleanup(session.close)
        external = session._grant()
        # The solver's browser gets these domains with its grant.
        allowed = grants.grant.call_args.args[1]
        # Live ingress task6087233057: these CONNECTs were rejected403
        # after an authenticated Upwork CONNECT had returned200.
        for host in ('assets.static-upwork.com', 'transcend-cdn.com'):
            permitted = any(host == item or host.endswith('.' + item) for item in allowed)
            self.assertTrue(permitted, host + ' denied to solver')
            with self.assertRaises(SolverError):
                solver._validate('https://' + host + '/script.js', external)
        self.assertFalse(any('unrelated.example' == item or
            'unrelated.example'.endswith('.' + item) for item in allowed))

    def test_submission_timeout_is_not_replayed_but_later_request_can_submit(self):
        api = Session([TimeoutError(self.key + self.proxy)])
        solver = self.make(CaptchaAISolver, api)
        with self.assertRaises(SolverUnsettled) as error:
            solver.solve('https://www.upwork.com/jobs/~1', self.proxy)
        self.assertNotIn(self.key, str(error.exception))
        self.assertEqual(json.loads(self.path.read_text())['status'], 'submitting')
        api.posts.append(Response({'status': 0, 'request': 'ERROR_ZERO_BALANCE'}))
        with self.assertRaisesRegex(SolverError, 'captchaai_task_rejected'):
            self.make(CaptchaAISolver, api).solve('https://www.upwork.com/jobs/~2', self.proxy)
        self.assertEqual(len(api.calls), 2)

    def test_google_challenges_are_rejected_before_any_paid_submission(self):
        for solver_type in (CaptchaAISolver, ImpulseSolver):
            for url in ('https://trends.google.com/trends/api/explore',
                        'https://www.google.com/sorry/index'):
                with self.subTest(solver=solver_type.service, url=url):
                    api = Session()
                    solver = self.make(solver_type, api)
                    with self.assertRaisesRegex(SolverError, 'solver_target_or_proxy_invalid'):
                        solver.solve(url, self.proxy)
                    self.assertEqual(api.calls, [])
                    self.assertFalse(self.path.exists())

    def test_recaptcha_token_is_not_a_cloudflare_cookie_solution(self):
        solver = self.make(CaptchaAISolver, Session())
        with self.assertRaisesRegex(SolverError, 'solver_solution_invalid'):
            solver._solution({'token': 'fixture-recaptcha-token'})

    def test_poll_timeout_preserves_task_id_and_next_request_can_submit(self):
        api = Session([Response({'status': 1, 'request': '12345'})], [TimeoutError('private')])
        with self.assertRaises(SolverUnsettled):
            self.make(CaptchaAISolver, api).solve('https://www.upwork.com/jobs/~1', self.proxy)
        self.assertEqual(json.loads(self.path.read_text())['task_id'], '12345')
        api.posts.append(Response({'status': 0, 'request': 'ERROR_ZERO_BALANCE'}))
        with self.assertRaisesRegex(SolverError, 'captchaai_task_rejected'):
            self.make(CaptchaAISolver, api).solve('https://www.upwork.com/jobs/~2', self.proxy)
        self.assertEqual(sum(c[0] == 'post' for c in api.calls), 2)

    def test_known_captchaai_rejection_is_terminal_and_sanitized(self):
        api = Session([Response({'status': 0, 'request': 'ERROR_ZERO_BALANCE', 'debug': self.key})])
        with self.assertRaisesRegex(SolverError, '^captchaai_task_rejected$'):
            self.make(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(json.loads(self.path.read_text())['status'], 'terminal')

    def test_proxy_connection_failure_is_terminal_and_preserves_task_id(self):
        api = Session([Response({'status': 1, 'request': '12345'})],
                      [Response({'status': 0, 'request': 'ERROR_PROXY_CONNECTION_FAILED'})])
        with self.assertRaises(SolverError) as error:
            self.make(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        self.assertNotIsInstance(error.exception, SolverUnsettled)
        self.assertEqual(error.exception.provider_error, 'ERROR_PROXY_CONNECTION_FAILED')
        state = json.loads(self.path.read_text())
        self.assertEqual(state['status'], 'terminal')
        self.assertEqual(state['task_id'], '12345')
        self.assertEqual(state['provider_error'], 'ERROR_PROXY_CONNECTION_FAILED')
        self.assertEqual(sum(c[0] == 'post' for c in api.calls), 1)

    def test_deadline_stops_without_resubmission(self):
        api = Session([Response({'status': 1, 'request': '12345'})],
                      [Response({'status': 0, 'request': 'CAPCHA_NOT_READY'}) for _ in range(45)])
        with self.assertRaisesRegex(SolverUnsettled, 'deadline_exceeded'):
            self.make(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(sum(method == 'post' for method, _, _ in api.calls), 1)
        self.assertEqual(self.clock.now, 240)
        self.assertEqual(json.loads(self.path.read_text())['status'], 'pending')

    def test_impulse_one_submission_and_ready_result(self):
        api = Session([Response({'task_id': 'px_123', 'status': 'pending'}, 201)],
            [Response({'task_id': 'px_123', 'status': 'processing'}),
             Response({'task_id': 'px_123', 'status': 'ready', 'cookies': {'_px3': 'fake-cookie'},
                       'user_agent': 'Fake UA', 'expires_in': 560})])
        result = self.make(ImpulseSolver, api).solve('https://www.fiverr.com/search/gigs', self.proxy)
        self.assertEqual(result['expires_in'], 560)
        self.assertEqual(result['cookies'], {'_px3': 'fake-cookie'})
        self.assertEqual([c[0] for c in api.calls], ['post', 'get', 'get'])
        self.assertEqual(api.calls[0][2]['json'], {'site': 'fiverr', 'proxy': self.proxy})
        self.assertNotIn('fake-cookie', self.path.read_text())

    def test_impulse_unknown_submission_allows_an_independent_request(self):
        api = Session([TimeoutError(self.proxy)])
        with self.assertRaises(SolverUnsettled):
            self.make(ImpulseSolver, api).solve('https://www.fiverr.com/', self.proxy)
        api.posts.append(Response({'task_id': 'px_new', 'status': 'failed'}))
        with self.assertRaisesRegex(SolverError, 'impulse_task_terminal_failure'):
            self.make(ImpulseSolver, api).solve('https://www.fiverr.com/new', self.proxy)
        self.assertEqual(len(api.calls), 2)

    def test_impulse_terminal_failure_is_known(self):
        api = Session([Response({'task_id': 'px_123', 'status': 'failed', 'error': self.key}, 201)])
        with self.assertRaisesRegex(SolverError, '^impulse_task_terminal_failure$'):
            self.make(ImpulseSolver, api).solve('https://www.fiverr.com/', self.proxy)
        state = json.loads(self.path.read_text())
        self.assertEqual(state['status'], 'terminal')
        self.assertEqual(state['outcome'], 'failed')
        self.assertNotIn(self.key, self.path.read_text())

    def test_impulse_ip_blacklisted_is_named_with_its_task(self):
        # The code is kept in the error and the receipt, with the same task id.
        api = Session([Response({'task_id': 'px_123', 'status': 'failed', 'error_code': 'ip_blacklisted',
                                 'error': 'raw provider message'}, 201)])
        with self.assertRaisesRegex(SolverError, '^impulse_ip_blacklisted$') as raised:
            self.make(ImpulseSolver, api).solve('https://www.fiverr.com/', self.proxy)
        self.assertEqual((raised.exception.provider_error, raised.exception.task_id), ('ip_blacklisted', 'px_123'))
        state = json.loads(self.path.read_text())
        self.assertEqual((state['status'], state['outcome'], state['task_id'], state['provider_error']),
                         ('terminal', 'failed', 'px_123', 'ip_blacklisted'))
        self.assertNotIn('raw provider message', self.path.read_text())

    def test_impulse_unknown_error_code_stays_a_generic_failure(self):
        for code in ('something_new', 'Some raw text', None):
            with self.subTest(code=code):
                api = Session([Response({'task_id': 'px_123', 'status': 'failed', 'error_code': code}, 201)])
                with self.assertRaisesRegex(SolverError, '^impulse_task_terminal_failure$') as raised:
                    self.make(ImpulseSolver, api).solve('https://www.fiverr.com/', self.proxy)
                self.assertIsNone(raised.exception.provider_error)
                self.assertNotIn('provider_error', json.loads(self.path.read_text()))
                if code:
                    self.assertNotIn(code, self.path.read_text())

    def test_invalid_state_is_preserved_before_an_independent_request(self):
        self.path.parent.mkdir()
        self.path.write_text('broken', encoding='utf-8')
        api = Session([Response({'task_id': 'px_new', 'status': 'failed'})])
        with self.assertRaisesRegex(SolverError, 'impulse_task_terminal_failure'):
            self.make(ImpulseSolver, api).solve('https://www.fiverr.com/', self.proxy)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(next(self.root.glob('unknown-outcomes/*/original.json')).read_bytes(), b'broken')

    def test_control_redirect_is_unknown_and_not_followed(self):
        api = Session([Response({}, 302)])
        with self.assertRaises(SolverUnsettled):
            self.make(ImpulseSolver, api).solve('https://www.fiverr.com/', self.proxy)
        self.assertFalse(api.calls[0][2]['allow_redirects'])
        self.assertEqual(json.loads(self.path.read_text())['status'], 'submitting')

    def test_target_and_proxy_validated_before_submission(self):
        api = Session()
        with self.assertRaisesRegex(SolverError, 'target_or_proxy_invalid'):
            self.make(ImpulseSolver, api).solve('https://evil.example/', self.proxy)
        self.assertFalse(self.path.exists())
        self.assertEqual(api.calls, [])


if __name__ == '__main__':
    unittest.main()
