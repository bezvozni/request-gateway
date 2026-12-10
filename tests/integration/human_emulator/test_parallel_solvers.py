"""Concurrent fake solver calls; no supplier calls or real credentials."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import multiprocessing
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from request_gateway.human_emulator.errors import SolverError, SolverUnsettled
from request_gateway import CaptchaAISolver, ImpulseSolver

from tests.unit.human_emulator.test_solvers import Response, Session


def hold_slot(root, entered, finish):
    from request_gateway.human_emulator.tasks.slots import SolverSlots

    with SolverSlots(root).claim(time.monotonic() + 5, time.monotonic, time.sleep) as path:
        path.write_text(json.dumps({'status': 'pending'}), encoding='utf-8')
        entered.set()
        finish.wait(10)
        path.write_text(json.dumps({'status': 'terminal'}), encoding='utf-8')


class ParallelSolverTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='parallel-test-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_four_calls_on_same_solver_isolate_sessions_results_and_state(self):
        barrier = threading.Barrier(4)
        sessions = []

        class API(Session):
            def __init__(self):
                super().__init__()
                self.closed = False
                sessions.append(self)

            def post(self, url, **kwargs):
                proxy = kwargs['json']['proxy']
                index = proxy.split('worker')[1].split(':')[0]
                self.calls.append(('post', url, kwargs))
                barrier.wait(timeout=5)
                return Response({'task_id': 'px_' + index, 'status': 'ready',
                                 'cookies': {'_px3': 'cookie-' + index},
                                 'user_agent': 'Agent ' + index})

            def close(self):
                self.closed = True

        solver = ImpulseSolver('fake-key', state_dir=self.root)
        with patch('request_gateway.human_emulator.tasks.base.requests.Session', API):
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = [executor.submit(solver.solve, 'https://www.fiverr.com/',
                           f'http://worker{i}:fake-password@proxy.example:8080') for i in range(4)]
                results = [future.result(timeout=8) for future in futures]
        self.assertEqual([r['cookies']['_px3'] for r in results], ['cookie-' + str(i) for i in range(4)])
        self.assertEqual(len(sessions), 4)
        self.assertNotIn('deadline', solver.__dict__)
        self.assertTrue(all(s.closed and not s.trust_env and not s.proxies for s in sessions))
        records = list((self.root / 'parallel').glob('*.json'))
        self.assertEqual(len(records), 4)
        self.assertEqual({json.loads(p.read_text())['task_id'] for p in records}, {'px_' + str(i) for i in range(4)})
        for p in records:
            for secret in ('fake-key', 'fake-password', 'cookie-', 'Agent ', 'proxy.example'):
                self.assertNotIn(secret, p.read_text())

    def test_unknown_result_does_not_block_new_independent_submission(self):
        api = Session([TimeoutError('fake-key'), Response({'task_id': 'px_new', 'status': 'ready',
                       'cookies': {'_px3': 'new'}, 'user_agent': 'New'})])
        solver = ImpulseSolver('fake-key', state_dir=self.root, session=api)
        with self.assertRaises(SolverUnsettled):
            solver.solve('https://www.fiverr.com/', 'http://user:password@proxy.example:80')
        ImpulseSolver('fake-key', state_dir=self.root, session=api).solve(
            'https://www.fiverr.com/new', 'http://other:password@proxy.example:80')
        self.assertEqual(len(api.calls), 2)

    def test_captchaai_has_five_slots_and_the_impulse_keeps_four(self):
        from request_gateway.human_emulator.tasks.slots import SolverSlots, capacity

        self.assertEqual((capacity('captcha_ai'), capacity('the_impulse')), (5, 4))
        root = self.root / 'capacity'
        with ExitStack() as stack:
            paths = [stack.enter_context(SolverSlots(root, capacity=5).claim(
                time.monotonic() + 1, time.monotonic, time.sleep)) for _ in range(5)]
            self.assertEqual(sorted(p.name for p in paths), [f'slot-{i}.json' for i in range(5)])
            with self.assertRaisesRegex(SolverError, '^solver_queue_timeout$'):
                with SolverSlots(root, capacity=5).claim(
                        time.monotonic() + .1, time.monotonic, time.sleep):
                    pass
        self.assertTrue((root / 'parallel' / 'slot-4.lock').exists())

    def test_fifth_call_waits_then_reuses_terminal_slot(self):
        from request_gateway.human_emulator.tasks.slots import SolverSlots

        pool = SolverSlots(self.root)
        entered, release = threading.Event(), threading.Event()

        def waiter():
            entered.set()
            with pool.claim(time.monotonic() + 3, time.monotonic, time.sleep) as path:
                release.set()
                return path

        with ExitStack() as stack:
            paths = [stack.enter_context(pool.claim(time.monotonic()+2, time.monotonic, time.sleep))
                     for _ in range(4)]
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(waiter)
                self.assertTrue(entered.wait(1))
                self.assertFalse(release.wait(.15))
                for path in paths:
                    path.write_text('{"status":"terminal"}')
                # No task has been submitted in this test; release all slots.
                stack.close()
                self.assertIn(future.result(timeout=3), paths)

    def test_queue_deadline_does_not_submit_or_touch_reserved_state(self):
        from request_gateway.human_emulator.tasks.slots import SolverSlots

        pool = SolverSlots(self.root)
        api = Session()
        with ExitStack() as stack:
            for _ in range(4):
                stack.enter_context(pool.claim(time.monotonic()+2, time.monotonic, time.sleep))
            with self.assertRaisesRegex(SolverError, '^solver_queue_timeout$'):
                ImpulseSolver('fake-key', state_dir=self.root, session=api, timeout=.1).solve(
                    'https://www.fiverr.com/', 'http://user:password@proxy.example:80')
        self.assertEqual(api.calls, [])
        self.assertFalse(list((self.root / 'parallel').glob('*.json')))

    def test_unknown_later_slot_is_preserved_before_first_slot_admission(self):
        root = self.root/'parallel'
        root.mkdir()
        path = root/'slot-3.json'
        for content in ('{"status":"pending"}', 'broken'):
            path.write_text(content)
            for _ in range(2):
                api = Session([Response({'task_id': 'px_new', 'status': 'ready',
                                        'cookies': {'_px3': 'new'}, 'user_agent': 'New'})])
                ImpulseSolver('fake-key', state_dir=self.root, session=api).solve(
                    'https://www.fiverr.com/', 'http://user:password@proxy.example:80')
                self.assertEqual(len(api.calls), 1)
        self.assertTrue((root/'slot-0.json').exists())
        self.assertEqual(len(list(self.root.glob('unknown-outcomes/*/original.json'))), 2)

    def test_crashed_process_releases_lock_and_pending_is_preserved_for_new_tasks(self):
        from request_gateway.human_emulator.tasks.slots import SolverSlots

        context = multiprocessing.get_context('spawn')
        entered, finish = context.Event(), context.Event()
        process = context.Process(target=hold_slot, args=(str(self.root), entered, finish))
        process.start()
        try:
            self.assertTrue(entered.wait(5))
            # A live pending task does not prevent another worker using a free slot.
            with SolverSlots(self.root).claim(time.monotonic()+2, time.monotonic, time.sleep):
                pass
            process.terminate()
            process.join(5)
            self.assertFalse(process.is_alive())
            with SolverSlots(self.root).claim(time.monotonic()+2, time.monotonic, time.sleep):
                pass
            self.assertEqual(len(list(self.root.glob('unknown-outcomes/*/original.json'))), 1)
        finally:
            # A killed Event waiter can leave its condition semaphore locked.
            # Reap the test child without signalling its abandoned IPC objects.
            if process.is_alive():
                process.terminate()
            process.join(5)

    def test_four_processes_share_limit_and_release_slots_after_completion(self):
        from request_gateway.human_emulator.tasks.slots import SolverSlots

        context = multiprocessing.get_context('spawn')
        finish = context.Event()
        entered = [context.Event() for _ in range(4)]
        processes = [context.Process(target=hold_slot, args=(str(self.root), event, finish))
                     for event in entered]
        try:
            for process in processes:
                process.start()
            self.assertTrue(all(event.wait(5) for event in entered))
            with self.assertRaisesRegex(SolverError, '^solver_queue_timeout$'):
                with SolverSlots(self.root).claim(time.monotonic()+.1, time.monotonic, time.sleep):
                    self.fail('fifth process exceeded the shared limit')
            finish.set()
            for process in processes:
                process.join(5)
                self.assertEqual(process.exitcode, 0)
            with SolverSlots(self.root).claim(time.monotonic()+1, time.monotonic, time.sleep):
                pass
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                if process.pid is not None:
                    process.join(5)

    def test_default_services_have_separate_pools(self):
        with patch('request_gateway.human_emulator.tasks.base.__file__', str(self.root/'tasks'/'base.py')):
            impulse = ImpulseSolver('fake-key')
            captcha = CaptchaAISolver('fake-key')
        self.assertEqual(impulse._parallel_root, self.root/'solvers'/'the_impulse'/'state')
        self.assertEqual(captcha._parallel_root, self.root/'solvers'/'captcha_ai'/'state')

    def test_custom_session_cannot_be_shared_by_concurrent_calls(self):
        api = Session()
        solver = ImpulseSolver('fake-key', session=api, state_dir=self.root)
        with solver._session_lock:
            with self.assertRaisesRegex(SolverError, '^solver_custom_session_busy$'):
                solver.solve('https://www.fiverr.com/', 'http://user:password@proxy.example:80')
        self.assertEqual(api.calls, [])
        self.assertFalse((self.root/'parallel').exists())

    def test_captchaai_uses_pool_and_preserves_wire_protocol(self):
        api = Session([Response({'status': 1, 'request': '123'})],
                      [Response({'status': 1, 'result': 'clearance', 'user_agent': 'Fake UA'})])
        solver = CaptchaAISolver('fake-key', session=api, state_dir=self.root, sleep=lambda _: None)
        result = solver.solve('https://www.upwork.com/', 'http://user:password@proxy.example:80')
        self.assertEqual(result['cookies'], {'cf_clearance': 'clearance'})
        self.assertEqual(len(list((self.root/'parallel').glob('*.json'))), 1)
        self.assertEqual(api.calls[0][2]['data']['proxytype'], 'HTTP')

    def test_four_captchaai_tasks_keep_poll_ids_and_cookies_separate(self):
        barrier = threading.Barrier(4)

        class API(Session):
            def post(self, url, **kwargs):
                self.task = kwargs['data']['pageurl'].rsplit('/', 1)[-1]
                return Response({'status': 1, 'request': self.task})

            def get(self, url, **kwargs):
                if kwargs['params']['id'] != self.task:
                    raise AssertionError('mixed task poll IDs')
                barrier.wait(timeout=5)
                return Response({'status': 1, 'result': 'clearance-' + self.task,
                                 'user_agent': 'Agent ' + self.task})

            def close(self):
                pass

        solver = CaptchaAISolver('fake-key', state_dir=self.root, sleep=lambda _: None)
        with patch('request_gateway.human_emulator.tasks.base.requests.Session', API):
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = [executor.submit(solver.solve, 'https://www.upwork.com/jobs/' + str(i),
                           f'http://worker{i}:password@proxy.example:80') for i in range(4)]
                results = [future.result(timeout=8) for future in futures]
        self.assertEqual([r['cookies']['cf_clearance'] for r in results],
                         ['clearance-' + str(i) for i in range(4)])


if __name__ == '__main__':
    unittest.main()
