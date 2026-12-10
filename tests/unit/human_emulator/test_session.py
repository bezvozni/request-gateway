import asyncio
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import AsyncMock, Mock

from request_gateway.human_emulator.session import ManagedSession
from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway import CaptchaAISolver
from request_gateway.session_manager.solving import WORKFLOW

GRANT_URL = 'http://g1:secret@bridge.example:1234'


def route():
    """A route as the route provider gives it: no password, no lease."""
    return dict(id='route-1', service='fixture', exit_ip='8.8.8.8', latency_ms=10,
                ends_at=time.time()+900, proxy_url='http://route-1@127.0.0.1:18888')


def fake_grants():
    """The pinggy service: a grant lets the solver into the route for one solve."""
    grants = Mock()
    grants.grant.side_effect = lambda route_id, domains, seconds=600: dict(
        grant_id='g1', route=route_id, exit_ip='8.8.8.8', domains=list(domains),
        ends_at=time.time()+seconds, external_proxy_url=GRANT_URL)
    return grants


def refused(code, status):
    return urllib.error.HTTPError('http://fixture.invalid', status, code, {},
                                  io.BytesIO(('{"error":"%s"}' % code).encode()))


def http_for(value):
    http = Mock()
    http.trust_env = False
    http.proxies = dict.fromkeys(('http', 'https'), value['proxy_url'])
    http.headers = {}
    http.get.return_value.status_code = 200
    http.get.return_value.text = '8.8.8.8'
    return http


def solver():
    value = Mock(timeout=240, domains=('upwork.com', 'www.upwork.com'),
                 proxy_domains=('challenges.cloudflare.com',))
    value.solve.return_value = dict(cookies={'cf_clearance': 'private-cookie'},
                                   user_agent='returned-agent', expires_in=120)
    return value


def managed(solver=None, **options):
    """A ManagedSession with the session manager's sites, as a resource session makes it."""
    return ManagedSession(solver, workflow=WORKFLOW, **options)


def solve(session, url):
    """The solve the session manager runs (the synchronous ``solve`` is gone)."""
    return asyncio.run(session.solve_async(url))


class ManagedSessionTests(unittest.TestCase):
    def setUp(self):
        self.route = route()
        self.http = http_for(self.route)
        self.solver = solver()
        self.grants = fake_grants()

    def borrowed(self):
        return managed(self.solver, grants=self.grants, route=self.route, http=self.http)

    def test_grant_lives_for_the_solve_and_the_result_reaches_the_callers_http(self):
        session = self.borrowed()
        result = solve(session, 'https://www.upwork.com/jobs/')
        self.assertTrue(session.ready)
        self.assertEqual(result['user_agent'], self.http.headers['User-Agent'])
        self.assertLess(session.deadline-time.monotonic(), 111)
        self.http.cookies.set.assert_called_once_with('cf_clearance', 'private-cookie',
                                                      domain='.upwork.com', path='/')
        self.solver.solve.assert_called_once_with('https://www.upwork.com/jobs/', GRANT_URL)
        self.assertNotIn('secret', repr(session))
        self.assertNotIn('private-cookie', repr(session))
        route_id, domains, seconds = self.grants.grant.call_args.args
        self.assertEqual(route_id, 'route-1')
        self.assertIn('challenges.cloudflare.com', domains)
        self.assertTrue(30 <= seconds <= 1800)
        # The grant lives for one solve; the route and the HTTP client stay the caller's.
        self.grants.revoke.assert_called_once_with('g1')
        session.close()
        self.http.close.assert_not_called()

    def test_a_route_and_an_http_client_or_browser_callbacks_are_required(self):
        with self.assertRaises(TypeError):
            managed(self.solver, grants=self.grants, http=self.http)
        with self.assertRaisesRegex(ValueError, '^managed_http_or_adapter_required$'):
            managed(self.solver, grants=self.grants, route=self.route)

    def test_grants_come_from_the_caller_before_a_solver_is_made(self):
        # The gateway gives the pinggy service's client; the human emulator has no default.
        workflow = Mock()
        with self.assertRaisesRegex(ValueError, '^managed_grants_required$'):
            ManagedSession(target='https://www.upwork.com/', workflow=workflow, grants=None,
                           route=self.route, http=self.http)
        workflow.create_solver.assert_not_called()

    def test_unknown_paid_outcome_cannot_be_resubmitted(self):
        self.solver.solve.side_effect = SolverUnsettled('solver_control_result_unknown')
        session = self.borrowed()
        with self.assertRaises(SolverUnsettled):
            solve(session, 'https://upwork.com/')
        with self.assertRaises(SolverError):
            solve(session, 'https://upwork.com/')
        self.solver.solve.assert_called_once()
        self.grants.revoke.assert_called_once_with('g1')

    def test_a_refused_grant_is_a_solver_error_before_payment(self):
        for code, status, expected in (('external_bridge_unavailable', 503, 'external_bridge_unavailable'),
                                       ('routes_unavailable', 503, 'routes_unavailable'),
                                       ('unknown_route', 404, 'unknown_route'),
                                       ('something_else', 500, 'managed_grant_failed')):
            with self.subTest(code=code):
                self.grants.grant.side_effect = refused(code, status)
                with self.assertRaisesRegex(SolverError, f'^{expected}$'):
                    solve(self.borrowed(), 'https://upwork.com/')
        self.solver.solve.assert_not_called()

    def test_a_grant_for_another_route_or_ip_is_rejected_before_payment(self):
        for change in (dict(route='other'), dict(exit_ip='8.8.4.4'),
                       dict(external_proxy_url='http://other:secret@bridge.example:1234'),
                       dict(external_proxy_url='http://g1@bridge.example:1234')):
            with self.subTest(change=change):
                grant = dict(grant_id='g1', route='route-1', exit_ip='8.8.8.8', domains=['upwork.com'],
                             ends_at=time.time()+600, external_proxy_url=GRANT_URL)
                self.grants.grant.side_effect = None
                self.grants.grant.return_value = dict(grant, **change)
                with self.assertRaisesRegex(SolverError, '^managed_grant_invalid$'):
                    solve(self.borrowed(), 'https://upwork.com/')
        self.solver.solve.assert_not_called()

    def test_wrong_route_client_proxy_and_environment_rejected(self):
        for field in ('trust_env', 'proxies'):
            with self.subTest(field=field):
                self.http.trust_env = field == 'trust_env'
                self.http.proxies = {} if field == 'proxies' else dict.fromkeys(
                    ('http', 'https'), self.route['proxy_url'])
                with self.assertRaisesRegex(SolverError, 'binding'):
                    self.borrowed().open()
        # The proxy's user name must be the route's id.
        self.route['proxy_url'] = 'http://route-2@127.0.0.1:18888'
        with self.assertRaisesRegex(SolverError, '^managed_route_invalid$'):
            self.borrowed().open()

    def test_ip_change_before_or_after_solve_is_terminal(self):
        for after in (False, True):
            with self.subTest(after=after):
                self.solver.reset_mock()
                first = Mock(status_code=200, text='8.8.8.8')
                changed = Mock(status_code=200, text='8.8.4.4')
                self.http.get.side_effect = [first, changed] if after else [changed]
                with self.assertRaisesRegex(SolverError, 'ip_changed'):
                    solve(self.borrowed(), 'https://upwork.com/')
                self.assertEqual(self.solver.solve.call_count, int(after))

    def test_short_route_and_invalid_target_never_submit(self):
        for short in (False, True):
            with self.subTest(short=short):
                self.route['ends_at'] = time.time() + (100 if short else 900)
                with self.assertRaises(SolverError):
                    solve(self.borrowed(), 'https://upwork.com/' if short else 'https://other.example/')
        self.solver.solve.assert_not_called()
        self.grants.grant.assert_not_called()

    def test_ready_never_allows_second_paid_solve(self):
        session = self.borrowed()
        solve(session, 'https://upwork.com/')
        with self.assertRaisesRegex(SolverError, 'already_attempted'):
            solve(session, 'https://upwork.com/')
        self.solver.solve.assert_called_once()

    def test_short_parent_budget_rejects_before_ip_or_submission(self):
        original = deepcopy(self.route)
        session = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
                          max_remaining_seconds=self.solver.timeout + 79)
        with self.assertRaisesRegex(SolverError, '^managed_session_too_short$'):
            solve(session, 'https://upwork.com/')
        self.http.get.assert_not_called()
        self.solver.solve.assert_not_called()
        self.grants.grant.assert_not_called()
        self.assertEqual(self.route, original)

    def test_a_route_without_an_end_is_bounded_by_the_budget_or_the_own_window(self):
        # A VPN route has no fixed end.
        now = [1000.0]
        self.route['ends_at'] = None
        budgeted = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
            max_remaining_seconds=340, clock=lambda: now[0], wall_clock=lambda: 10000.0)
        budgeted.open()
        self.assertEqual(budgeted.deadline, 1340.0)
        own = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
            ttl_seconds=600, clock=lambda: now[0], wall_clock=lambda: 10000.0)
        own.open()
        self.assertEqual(own.deadline, 1600.0)

    def test_parent_budget_starts_at_construction_and_does_not_restart_at_open(self):
        now = [1000.0]
        self.route['ends_at'] = 10900.0
        session = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
            max_remaining_seconds=340, clock=lambda: now[0], wall_clock=lambda: 10000.0)
        now[0] += 25
        with self.assertRaisesRegex(SolverError, '^managed_session_too_short$'):
            solve(session, 'https://upwork.com/')
        self.assertEqual(session.deadline, 1340.0)
        self.http.get.assert_not_called()
        self.solver.solve.assert_not_called()

    def test_delayed_ip_callback_cannot_spend_parent_budget_then_submit(self):
        now = [1000.0]
        self.route['ends_at'] = 10900.0
        def delayed_get(*args, **kwargs):
            now[0] += 25
            return Mock(status_code=200, text='8.8.8.8')
        self.http.get.side_effect = delayed_get
        session = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
            max_remaining_seconds=340, clock=lambda: now[0], wall_clock=lambda: 10000.0)
        with self.assertRaisesRegex(SolverError, '^managed_session_too_short$'):
            solve(session, 'https://upwork.com/')
        self.http.get.assert_called_once()
        self.solver.solve.assert_not_called()
        self.assertFalse(session.attempted)

    def test_async_delayed_browser_callback_rechecks_parent_budget_before_submission(self):
        now = [1000.0]
        self.route['ends_at'] = 10900.0
        async def observe():
            now[0] += 25
            return '8.8.8.8'
        apply = AsyncMock(return_value={'applied': True})
        session = managed(self.solver, grants=self.grants, route=self.route,
            observe_ip=observe, apply_solution=apply, max_remaining_seconds=340,
            clock=lambda: now[0], wall_clock=lambda: 10000.0)
        with self.assertRaisesRegex(SolverError, '^managed_session_too_short$'):
            asyncio.run(session.solve_async('https://upwork.com/'))
        self.solver.solve.assert_not_called()
        apply.assert_not_awaited()
        self.grants.grant.assert_not_called()

    def test_parent_budget_validates_finite_nonnegative_numeric_values(self):
        for value in (-1, float('inf'), float('-inf'), float('nan'), True, False, '60', object()):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, '^managed_max_remaining_seconds_invalid$'):
                    managed(self.solver, grants=self.grants, route=self.route, http=self.http,
                            max_remaining_seconds=value)
        zero = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
                       max_remaining_seconds=0)
        with self.assertRaisesRegex(SolverError, '^managed_session_expired$'):
            zero.open()
        self.http.get.assert_not_called()
        self.solver.solve.assert_not_called()

    def test_parent_budget_keeps_original_route_and_solution_deadlines(self):
        now = [1000.0]
        self.route['ends_at'] = 10900.0
        session = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
            max_remaining_seconds=400, clock=lambda: now[0], wall_clock=lambda: 10000.0)
        session.open()
        self.assertEqual(session.deadline, 1400.0)
        solve(session, 'https://upwork.com/')
        self.assertEqual(session.deadline, 1110.0)
        self.assertEqual(self.route['ends_at'], 10900.0)
        self.solver.solve.assert_called_once()
        self.route['ends_at'] = 10250.0
        short = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
            max_remaining_seconds=600, clock=lambda: now[0], wall_clock=lambda: 10000.0)
        short.open()
        self.assertEqual(short.deadline, 1250.0)

    def test_route_end_blocks_reuse(self):
        now = [0]
        session = managed(self.solver, grants=self.grants, route=self.route, http=self.http,
                          clock=lambda: now[0])
        session.open()
        now[0] = 901
        with self.assertRaisesRegex(SolverError, 'expired'):
            solve(session, 'https://upwork.com/')
        self.solver.solve.assert_not_called()

    def test_existing_unknown_is_preserved_and_managed_entry_attempts_new_task(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'parallel' / 'slot-0.json'
            path.parent.mkdir()
            path.write_text('{"status":"submitting"}', encoding='utf-8')
            api = Mock()
            api.post.side_effect = TimeoutError('fixture new attempt')
            real_solver = CaptchaAISolver('test-key', session=api, state_dir=directory)
            with self.assertRaises(SolverUnsettled):
                solve(managed(real_solver, grants=self.grants, route=deepcopy(self.route),
                              http=self.http), 'https://upwork.com/')
            api.post.assert_called_once()
            self.assertEqual(next(Path(directory).glob('unknown-outcomes/*/original.json')).read_bytes(),
                             b'{"status":"submitting"}')
