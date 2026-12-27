"""What the session service tells the shared telemetry: sessions, challenges, solves (D-156)."""
import contextlib
import io
import json
from types import SimpleNamespace
import unittest

from request_gateway.session_manager.solver_rotation import SolverRotation
from request_gateway.session_manager.telemetry import SessionTelemetry, solve_prices

from tests.support.telemetry import key, meter, points


class SessionTelemetryTests(unittest.TestCase):
    """Sessions, challenges and solves by site, and which solvers a site may use (D-156)."""

    def setUp(self):
        self.meter, self.reader = meter()
        self.telemetry = SessionTelemetry(self.meter, prices={'capzy': 0.002})

    def test_session_changes_are_counted_by_site_state_and_reason(self):
        self.telemetry.changed('fiverr', 'created', 'pool')
        self.telemetry.changed('fiverr', 'ended', 'idle')
        self.telemetry.changed('fiverr', 'ended', 'idle')
        self.telemetry.changed('upwork', 'failed', 'resource_target_rejected')
        self.assertEqual(points(self.reader, 'gateway.session.changes'), {
            key({'gateway.site': 'fiverr', 'gateway.session.state': 'created', 'gateway.session.reason': 'pool'}): 1,
            key({'gateway.site': 'fiverr', 'gateway.session.state': 'ended', 'gateway.session.reason': 'idle'}): 2,
            key({'gateway.site': 'upwork', 'gateway.session.state': 'failed',
                 'gateway.session.reason': 'resource_target_rejected'}): 1})

    def test_challenges_are_counted_by_verdict_and_action(self):
        self.telemetry.challenged('fiverr', 'challenge', 'solve')
        self.telemetry.challenged('trends', 'blocked', 'replace')
        self.assertEqual(points(self.reader, 'gateway.challenges'), {
            key({'gateway.site': 'fiverr', 'gateway.challenge.verdict': 'challenge',
                 'gateway.challenge.action': 'solve'}): 1,
            key({'gateway.site': 'trends', 'gateway.challenge.verdict': 'blocked',
                 'gateway.challenge.action': 'replace'}): 1})

    def test_a_solve_is_counted_with_its_time_and_a_done_one_with_its_price(self):
        done = {'service': 'capzy', 'kind': 'perimeterx', 'seconds': 31.5, 'outcome': 'done', 'error': None}
        failed = {'service': 'captcha_ai', 'kind': 'cloudflare', 'seconds': 12.0, 'outcome': 'failed',
                  'error': 'captchaai_error_captcha_unsolvable'}
        self.telemetry.solved('fiverr', done)
        self.telemetry.solved('fiverr', done)
        self.telemetry.solved('freelancehunt', failed)
        base = {'gateway.solver': 'capzy', 'gateway.captcha.kind': 'perimeterx', 'gateway.outcome': 'done'}
        self.assertEqual(points(self.reader, 'gateway.captcha.solves'), {
            key({'gateway.site': 'fiverr', **base}): 2,
            key({'gateway.site': 'freelancehunt', 'gateway.solver': 'captcha_ai', 'gateway.captcha.kind': 'cloudflare',
                 'gateway.outcome': 'failed', 'error.type': 'captchaai_error_captcha_unsolvable'}): 1})
        durations = points(self.reader, 'gateway.captcha.solve.duration')
        self.assertEqual(durations[key({'gateway.site': 'fiverr', **base})], 2)
        # captcha_ai has no price: its cost is unknown, not zero.
        self.assertEqual(points(self.reader, 'gateway.captcha.cost'),
                         {key({'gateway.site': 'fiverr', 'gateway.solver': 'capzy'}): 0.004})

    def test_a_refused_solve_is_counted_with_the_services_own_code(self):
        self.telemetry.solved('upwork', {'service': 'capsolver', 'kind': 'cloudflare', 'seconds': 20.0,
                                         'outcome': 'failed', 'error': 'capsolver_task_rejected',
                                         'provider_error': 'ERROR_PROXY_CONNECT_REFUSED'})
        self.assertEqual(points(self.reader, 'gateway.captcha.solves'), {key({
            'gateway.site': 'upwork', 'gateway.solver': 'capsolver', 'gateway.captcha.kind': 'cloudflare',
            'gateway.outcome': 'failed', 'error.type': 'capsolver_task_rejected',
            'gateway.captcha.provider_error': 'ERROR_PROXY_CONNECT_REFUSED'}): 1})

    def test_a_solve_that_never_reached_a_service_is_unknown_service(self):
        self.telemetry.solved('fiverr', {'service': None, 'kind': None, 'seconds': 0.1, 'outcome': 'failed',
                                         'error': 'external_bridge_unavailable'})
        self.assertEqual(points(self.reader, 'gateway.captcha.solves'), {key({
            'gateway.site': 'fiverr', 'gateway.solver': 'unknown', 'gateway.captcha.kind': 'unknown',
            'gateway.outcome': 'failed', 'error.type': 'external_bridge_unavailable'}): 1})
        self.assertEqual(points(self.reader, 'gateway.captcha.cost'), {})

    def test_a_service_set_aside_is_unavailable_for_its_site(self):
        now = [1000.0]
        fiverr, trends = SimpleNamespace(name='fiverr'), SimpleNamespace(name='trends')
        rotation = SolverRotation(lambda site: ('capzy', 'the_impulse') if site is fiverr else (),
                                  wall_clock=lambda: now[0])
        rotation.aside[('fiverr', 'capzy')] = 1100.0
        service = SimpleNamespace(rotation=rotation, sites={'fiverr': fiverr, 'trends': trends})
        self.telemetry.refresh(service)
        self.assertEqual(points(self.reader, 'gateway.solver.available'), {
            key({'gateway.site': 'fiverr', 'gateway.solver': 'capzy'}): 0,
            key({'gateway.site': 'fiverr', 'gateway.solver': 'the_impulse'}): 1})
        now[0] = 1100.0
        self.telemetry.refresh(service)
        self.assertEqual(points(self.reader, 'gateway.solver.available')[
            key({'gateway.site': 'fiverr', 'gateway.solver': 'capzy'})], 1)


class SolvePricesTests(unittest.TestCase):
    """The cost of a solve comes from USD prices by service in the settings (D-156)."""

    def test_prices_are_usd_per_service_and_a_bad_pair_is_left_out_and_logged(self):
        self.assertEqual(solve_prices('capzy=0.0012, captcha_ai=0'), {'capzy': 0.0012, 'captcha_ai': 0.0})
        self.assertEqual(solve_prices(''), {})
        self.assertEqual(solve_prices(None), {})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(solve_prices('capzy=0.001,capsolver=free,=1,the_impulse=-1,nan_one=nan,x'),
                             {'capzy': 0.001})
        event = json.loads(out.getvalue())
        self.assertEqual(event['entries'], ['capsolver', '=1', 'the_impulse', 'nan_one', 'x'])


if __name__ == '__main__':
    unittest.main()
