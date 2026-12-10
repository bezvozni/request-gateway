"""Independent requests continue after an abandoned attempt; fake APIs only."""
from contextlib import ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from request_gateway import CaptchaAISolver, ImpulseSolver, SolverAttemptUnresolved
from request_gateway.human_emulator.tasks.abandoned import preserve_unknown
from request_gateway.human_emulator.tasks.slots import SolverSlots

from tests.unit.human_emulator.test_solvers import Clock, Response, Session


def crash_snapshot(directory):
    root = Path(directory)
    marker = root / 'parallel/slot-0.json'
    unlink = Path.unlink

    def terminate(path, *args, **kwargs):
        if path == marker:
            os._exit(31)
        return unlink(path, *args, **kwargs)

    with patch.object(Path, 'unlink', terminate):
        preserve_unknown(marker, root)


class ContinuationTests(unittest.TestCase):
    """An unknown paid outcome is kept as it is, never replayed, and blocks nothing (D-081)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.proxy = 'http://fixture:password@proxy.example:8080'

    def saved(self, root=None):
        return [p.read_bytes() for p in (root or self.root).glob('unknown-outcomes/*/original.json')]

    def test_both_services_preserve_unknown_and_only_submit_new_request(self):
        for cls in (CaptchaAISolver, ImpulseSolver):
            with self.subTest(service=cls.service):
                root = self.root / cls.service
                marker = root / 'parallel/slot-2.json'
                marker.parent.mkdir(parents=True)
                original = b'{"status":"submitting","task_id":null}'
                marker.write_bytes(original)
                api = (Session([Response({'status': 1, 'request': 'new'})],
                               [Response({'status': 1, 'result': 'new-cookie', 'user_agent': 'New'})])
                       if cls is CaptchaAISolver else Session([Response({'task_id': 'px_new',
                           'status': 'ready', 'cookies': {'_px3': 'new'}, 'user_agent': 'New'})]))
                clock = Clock()
                result = cls('fixture', session=api, state_dir=root, clock=clock,
                             sleep=clock.sleep).solve('https://' + cls.domains[0] + '/', self.proxy)
                self.assertTrue(result['cookies'])
                self.assertEqual(self.saved(root), [original])
                self.assertEqual(sum(method == 'post' for method, *_ in api.calls), 1)
                self.assertTrue(all(options['params']['id'] == 'new'
                    for method, _, options in api.calls if method == 'get'))

    def test_lost_post_reply_does_not_stop_next_independent_call(self):
        api = Session([TimeoutError('private'), Response({'task_id': 'px_new', 'status': 'ready',
                      'cookies': {'_px3': 'new'}, 'user_agent': 'New'})])
        solver = ImpulseSolver('fixture', session=api, state_dir=self.root)
        with self.assertRaises(SolverAttemptUnresolved) as caught:
            solver.solve('https://www.fiverr.com/old', self.proxy)
        self.assertTrue(caught.exception.independent_requests_allowed)
        self.assertFalse(caught.exception.automatic_original_retry)
        self.assertEqual(len(api.calls), 1)
        solver.solve('https://www.fiverr.com/new', self.proxy)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(len(self.saved()), 1)
        self.assertEqual(json.loads(self.saved()[0])['status'], 'submitting')

    def test_broken_json_is_preserved_before_slot_reuse(self):
        marker = self.root / 'parallel/slot-0.json'
        marker.parent.mkdir()
        original = b'{broken receipt'
        marker.write_bytes(original)
        with SolverSlots(self.root).claim(time.monotonic()+1, time.monotonic, time.sleep):
            pass
        self.assertEqual(self.saved(), [original])
        self.assertFalse(marker.exists())

    def test_snapshot_failure_never_loses_original_or_submits(self):
        parallel = self.root / 'parallel'
        parallel.mkdir()
        original = b'{"status":"pending"}'
        for slot in range(4):
            (parallel / f'slot-{slot}.json').write_bytes(original)
        api = Session()
        clock = Clock()
        with patch('request_gateway.human_emulator.tasks.abandoned.write_atomic', side_effect=OSError('disk')):
            with self.assertRaises(Exception):
                ImpulseSolver('fixture', state_dir=self.root, session=api, timeout=.1,
                              clock=clock, sleep=clock.sleep).solve(
                    'https://www.fiverr.com/', self.proxy)
        for slot in range(4):
            self.assertEqual((parallel / f'slot-{slot}.json').read_bytes(), original)
        self.assertEqual(api.calls, [])

    def test_unwritable_old_snapshot_does_not_block_other_healthy_slots(self):
        marker = self.root / 'parallel/slot-0.json'
        marker.parent.mkdir()
        original = b'{"status":"pending"}'
        marker.write_bytes(original)
        with patch('request_gateway.human_emulator.tasks.abandoned.write_atomic', side_effect=OSError('disk')):
            with SolverSlots(self.root).claim(time.monotonic()+1, time.monotonic, time.sleep) as path:
                self.assertNotEqual(path, marker)
        self.assertEqual(marker.read_bytes(), original)

    def test_snapshot_before_unlink_is_idempotent_after_interruption(self):
        marker = self.root / 'parallel/slot-0.json'
        marker.parent.mkdir()
        original = b'{"status":"pending","task_id":"old"}'
        marker.write_bytes(original)
        unlink = Path.unlink

        def interrupted(path, *args, **kwargs):
            if path == marker:
                raise OSError('fixture interruption')
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', interrupted), self.assertRaises(OSError):
            preserve_unknown(marker, self.root)
        preserve_unknown(marker, self.root)
        self.assertEqual(self.saved(), [original])
        self.assertFalse(marker.exists())

    def test_active_slot_is_not_archived_and_parallel_limit_remains_four(self):
        with ExitStack() as locks:
            paths = [locks.enter_context(SolverSlots(self.root).claim(
                time.monotonic()+1, time.monotonic, time.sleep)) for _ in range(4)]
            for path in paths:
                path.write_text('{"status":"pending"}')
            with self.assertRaisesRegex(Exception, 'solver_queue_timeout'):
                with SolverSlots(self.root).claim(time.monotonic()+.05, time.monotonic, time.sleep):
                    self.fail('fifth active owner admitted')
            self.assertFalse(self.saved())

    def run_crash(self, target, expected):
        child = multiprocessing.get_context('spawn').Process(target=target, args=(str(self.root),))
        child.start()
        child.join(10)
        try:
            self.assertEqual(child.exitcode, expected)
        finally:
            if child.is_alive():
                child.kill()
                child.join(5)

    def test_process_exit_after_snapshot_recovers_without_waiting_for_old_outcome(self):
        marker = self.root / 'parallel/slot-0.json'
        marker.parent.mkdir()
        original = b'{"status":"submitting"}'
        marker.write_bytes(original)
        self.run_crash(crash_snapshot, 31)
        self.assertEqual(marker.read_bytes(), original)
        self.assertEqual(self.saved(), [original])
        api = Session([Response({'task_id': 'px_new', 'status': 'ready',
                                'cookies': {'_px3': 'new'}, 'user_agent': 'New'})])
        ImpulseSolver('fixture', state_dir=self.root, session=api).solve('https://www.fiverr.com/new', self.proxy)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(self.saved(), [original])


if __name__ == '__main__':
    unittest.main()
