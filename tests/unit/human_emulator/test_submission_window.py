"""A queue may not consume the minimum first-result request window."""
from contextlib import contextmanager
from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import patch

from request_gateway import SolverSubmissionWindowTooShort
from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway import CaptchaAISolver
from request_gateway.human_emulator.tasks.base import _Solver

from tests.unit.human_emulator.test_solvers import Clock, Response, Session


class SubmissionWindowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.proxy = 'http://fixture:password@proxy.example:8080'

    def test_queue_leaves_seventy_five_seconds_without_post_or_new_marker(self):
        @contextmanager
        def late_claim(pool, deadline, clock, sleep):
            self.clock.sleep(165)
            (self.root / 'parallel').mkdir()
            yield self.root / 'parallel/slot-0.json'

        api = Session([Response({'status': 0, 'request': 'ERROR_ZERO_BALANCE'})])
        solver = CaptchaAISolver('fixture', session=api, state_dir=self.root,
                                 clock=self.clock, sleep=self.clock.sleep)
        with patch('request_gateway.human_emulator.tasks.slots.SolverSlots.claim', late_claim):
            with self.assertRaisesRegex(SolverError, 'solver_submission_window_too_short') as error:
                solver.solve('https://www.upwork.com/', self.proxy)
        self.assertNotIsInstance(error.exception, SolverUnsettled)
        self.assertIs(error.exception.submission_attempted, False)
        self.assertIs(type(error.exception), SolverSubmissionWindowTooShort)
        self.assertEqual(api.calls, [])
        self.assertFalse(list(self.root.rglob('*.json')))
        self.assertEqual(self.clock.now, 165)

    def test_short_window_keeps_terminal_marker_unchanged(self):
        marker = self.root / 'parallel/slot-0.json'
        marker.parent.mkdir()
        original = b'{"status":"terminal","task_id":"old-fixture"}'
        marker.write_bytes(original)
        api = Session()
        solver = CaptchaAISolver('fixture', session=api, state_dir=self.root, timeout=20,
                                 clock=self.clock, sleep=self.clock.sleep)
        with self.assertRaisesRegex(SolverError, 'solver_submission_window_too_short'):
            solver.solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(marker.read_bytes(), original)
        self.assertEqual(api.calls, [])

    def test_sufficient_window_keeps_original_deadline_and_wire_protocol(self):
        api = Session([Response({'status': 1, 'request': 'fixture-task'})],
                      [Response({'status': 1, 'result': 'fixture-clearance', 'user_agent': 'Fixture UA'})])
        solver = CaptchaAISolver('fixture', session=api, state_dir=self.root, timeout=111,
                                 clock=self.clock, sleep=self.clock.sleep)
        solver.solve('https://www.upwork.com/', self.proxy)
        self.assertEqual([method for method, _, _ in api.calls], ['post', 'get'])
        self.assertEqual(api.calls[0][2]['timeout'], 45)
        self.assertEqual(self.clock.now, 20)

    def test_guard_write_time_is_rechecked_without_leaving_unknown_payment(self):
        write = _Solver._write

        def slow_write(worker, **state):
            write(worker, **state)
            if state['status'] == 'submitting':
                self.clock.sleep(131)

        api = Session()
        solver = CaptchaAISolver('fixture', session=api, state_dir=self.root,
                                 clock=self.clock, sleep=self.clock.sleep)
        with patch.object(_Solver, '_write', slow_write):
            with self.assertRaisesRegex(SolverError, 'solver_submission_window_too_short'):
                solver.solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(api.calls, [])
        state = json.loads((self.root / 'parallel/slot-0.json').read_bytes())
        self.assertEqual(state['status'], 'terminal')
        self.assertEqual(state['outcome'], 'not_submitted_deadline')
        self.assertNotIn('task_id', state)

    def test_old_unknown_is_preserved_and_short_window_still_prevents_post(self):
        marker = self.root / 'parallel/slot-2.json'
        marker.parent.mkdir()
        original = b'{"status":"pending","task_id":"old-fixture"}'
        marker.write_bytes(original)
        api = Session()
        solver = CaptchaAISolver('fixture', session=api, state_dir=self.root, timeout=20,
                                 clock=self.clock, sleep=self.clock.sleep)
        with self.assertRaisesRegex(SolverError, 'solver_submission_window_too_short'):
            solver.solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(api.calls, [])
        self.assertEqual([p.read_bytes() for p in self.root.glob('unknown-outcomes/*/original.json')], [original])


if __name__ == '__main__':
    unittest.main()
