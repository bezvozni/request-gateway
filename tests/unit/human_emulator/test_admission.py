"""Unknown attempts remain history; independent admissions continue."""
import json
from pathlib import Path
import tempfile
import unittest

from request_gateway import CaptchaAISolver, ImpulseSolver, SolverUnsettled, SolverAttemptUnresolved

from tests.unit.human_emulator.test_solvers import Clock, Response, Session


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='admission-test-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.proxy = 'http://test-user:test-password@proxy.example:8080'

    def test_old_parallel_pending_preserves_both_clients_history_then_admits(self):
        for solver_type, url in (
            (CaptchaAISolver, 'https://www.upwork.com/jobs/~1'),
            (ImpulseSolver, 'https://www.fiverr.com/'),
        ):
            with self.subTest(service=solver_type.service):
                root = self.root / solver_type.service
                marker = root / 'parallel' / 'slot-2.json'
                marker.parent.mkdir(parents=True)
                original = b'{"status":"pending","task_id":"old-owned-task"}'
                marker.write_bytes(original)
                api = (Session([Response({'status': 1, 'request': 'new'})], [Response(
                    {'status': 1, 'result': 'new', 'user_agent': 'New'})]) if solver_type is CaptchaAISolver
                    else Session([Response({'task_id': 'px_new', 'status': 'ready',
                        'cookies': {'_px3': 'new'}, 'user_agent': 'New'})]))
                solver = solver_type('test-key', session=api, state_dir=root)
                solver.sleep = lambda _: None
                solver.solve(url, self.proxy)
                self.assertEqual(sum(m == 'post' for m, *_ in api.calls), 1)
                self.assertEqual([p.read_bytes() for p in root.glob('unknown-outcomes/*/original.json')], [original])

    def test_invalid_json_is_preserved_without_blocking_independent_request(self):
        marker = self.root / 'parallel/slot-2.json'
        marker.parent.mkdir(parents=True)
        original = b'{invalid receipt'
        marker.write_bytes(original)
        api = Session([Response({'status': 1, 'request': 'new'})], [Response(
            {'status': 1, 'result': 'new', 'user_agent': 'New'})])
        solver = CaptchaAISolver('test-key', session=api, state_dir=self.root)
        solver.sleep = lambda _: None
        solver.solve('https://www.upwork.com/jobs/~1', self.proxy)
        self.assertEqual([p.read_bytes() for p in self.root.glob('unknown-outcomes/*/original.json')], [original])

    def test_submitted_timeout_remains_unknown_and_next_caller_can_continue(self):
        clock = Clock()
        api = Session([Response({'status': 1, 'request': 'new-owned-task'})],
                      [Response({'status': 0, 'request': 'CAPCHA_NOT_READY'}) for _ in range(20)])
        solver = CaptchaAISolver('test-key', session=api, state_dir=self.root,
                                 clock=clock, sleep=clock.sleep, timeout=111)
        with self.assertRaises(SolverUnsettled) as submitted:
            solver.solve('https://www.upwork.com/jobs/~1', self.proxy)
        self.assertEqual(str(submitted.exception), 'solver_deadline_exceeded')
        self.assertIsInstance(submitted.exception, SolverAttemptUnresolved)
        self.assertEqual(sum(method == 'post' for method, _, _ in api.calls), 1)
        self.assertGreater(sum(method == 'get' for method, _, _ in api.calls), 0)
        calls = list(api.calls)
        marker = self.root / 'parallel' / 'slot-0.json'
        self.assertEqual(json.loads(marker.read_bytes())['status'], 'pending')
        original = marker.read_bytes()
        api.posts.append(Response({'status': 1, 'request': 'independent'}))
        api.gets = [Response({'status': 1, 'result': 'new', 'user_agent': 'New'})]
        solver.solve('https://www.upwork.com/jobs/~2', self.proxy)
        self.assertEqual(sum(m == 'post' for m, *_ in api.calls), 2)
        self.assertEqual([p.read_bytes() for p in self.root.glob('unknown-outcomes/*/original.json')], [original])


if __name__ == '__main__':
    unittest.main()
