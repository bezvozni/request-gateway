"""Network/restart fixtures only; never real provider credentials or task state."""
import json
from email.utils import formatdate
import multiprocessing
import os
from pathlib import Path
import tempfile
import time
import unittest

import requests

from request_gateway.human_emulator.errors import SolverUnsettled
from request_gateway import CaptchaAISolver, ImpulseSolver

from tests.unit.human_emulator.test_solvers import Clock, Response, Session


class ResilienceFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.proxy = 'http://fixture:password@proxy.example:8080'

    def solver(self, cls, api):
        return cls('fixture', session=api, state_dir=self.root,
                   clock=self.clock, sleep=self.clock.sleep)


class NetworkResilienceTests(ResilienceFixture):
    def test_captchaai_retries_only_result_get_after_network_loss(self):
        api = Session([Response({'status': 1, 'request': 'fixture-old-id'})],
                      [requests.ConnectionError('private detail'),
                       Response({'status': 1, 'result': 'fixture-cookie', 'user_agent': 'Fixture'})])
        result = self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(result['cookies'], {'cf_clearance': 'fixture-cookie'})
        self.assertEqual([method for method, _, _ in api.calls], ['post', 'get', 'get'])
        self.assertEqual({options['params']['id'] for method, _, options in api.calls if method == 'get'}, {'fixture-old-id'})
        self.assertGreater(self.clock.now, 20)
        self.assertLess(self.clock.now, 240)

    def test_impulse_retries_result_get_after_transient_http_failure(self):
        unavailable = Response({}, status=503)
        api = Session([Response({'task_id': 'px_fixture', 'status': 'pending'})],
                      [unavailable, Response({'task_id': 'px_fixture', 'status': 'ready',
                                             'cookies': {'_px3': 'fixture'}, 'user_agent': 'Fixture'})])
        self.solver(ImpulseSolver, api).solve('https://www.fiverr.com/', self.proxy)
        self.assertEqual([method for method, _, _ in api.calls], ['post', 'get', 'get'])
        self.assertTrue(unavailable.closed)

    def test_lost_post_reply_is_never_retried(self):
        api = Session([requests.ConnectionError('private detail')])
        with self.assertRaises(SolverUnsettled):
            self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual([method for method, _, _ in api.calls], ['post'])
        state = json.loads((self.root/'parallel/slot-0.json').read_bytes())
        self.assertEqual(state['status'], 'submitting')
        self.assertNotIn('task_id', state)

    def test_repeated_network_loss_stops_at_original_deadline_without_repost(self):
        class Offline(Session):
            def get(self, url, **options):
                self.calls.append(('get', url, options))
                raise requests.ConnectionError('private detail')

        api = Offline([Response({'status': 1, 'request': 'old-id'})])
        with self.assertRaisesRegex(SolverUnsettled, 'deadline_exceeded'):
            self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(self.clock.now, 240)
        self.assertEqual(sum(method == 'post' for method, _, _ in api.calls), 1)
        self.assertEqual(json.loads((self.root/'parallel/slot-0.json').read_bytes())['status'], 'pending')

    def test_nontransient_get_and_transient_post_are_not_retried(self):
        for post_status, get_status in ((503, None), (200, 401)):
            with self.subTest(post_status=post_status):
                slot = self.root/'parallel/slot-0.json'
                slot.unlink(missing_ok=True)
                api = Session([Response({'status': 1, 'request': 'old-id'}, status=post_status)],
                              [] if get_status is None else [Response({}, status=get_status)])
                with self.assertRaises(SolverUnsettled):
                    self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
                self.assertEqual([method for method, _, _ in api.calls],
                                 ['post'] if get_status is None else ['post', 'get'])

    def test_retry_after_survives_restart_without_extending_deadline(self):
        limited = Response({}, status=429)
        limited.headers = {'Retry-After': '1200'}
        api = Session([Response({'status': 1, 'request': 'old-id'})], [limited])
        with self.assertRaisesRegex(SolverUnsettled, 'deadline_exceeded'):
            self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        self.assertEqual(self.clock.now, 240)
        marker = self.root/'parallel/slot-0.json'
        self.assertGreater(json.loads(marker.read_bytes())['retry_after_utc'], time.time())
        restored = Session([Response({}, status=429)])
        with self.assertRaisesRegex(Exception, 'solver_submission_rejected'):
            self.solver(CaptchaAISolver, restored).solve('https://www.upwork.com/jobs/new', self.proxy)
        self.assertEqual([method for method, *_ in restored.calls], ['post'])
        saved = json.loads(next(self.root.glob('unknown-outcomes/*/original.json')).read_bytes())
        self.assertGreater(saved['retry_after_utc'], time.time())

    def test_http_date_retry_after_is_preserved(self):
        limited = Response({}, status=503)
        future = time.time()+1200
        limited.headers = {'Retry-After': formatdate(future, usegmt=True)}
        api = Session([Response({'status': 1, 'request': 'old-id'})], [limited])
        with self.assertRaisesRegex(SolverUnsettled, 'deadline_exceeded'):
            self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        state = json.loads((self.root/'parallel/slot-0.json').read_bytes())
        self.assertAlmostEqual(state['retry_after_utc'], future, delta=1)
        self.assertEqual(self.clock.now, 240)

    def test_account_error_after_acceptance_is_not_a_terminal_task(self):
        api = Session([Response({'status': 1, 'request': 'old-id'})],
                      [Response({'status': 0, 'request': 'ERROR_ZERO_BALANCE'})])
        with self.assertRaises(SolverUnsettled):
            self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/', self.proxy)
        state = json.loads((self.root/'parallel/slot-0.json').read_bytes())
        self.assertEqual(state['status'], 'pending')
        self.assertEqual(state['task_id'], 'old-id')


def crash_after_accepted_post(directory, before_reply=False, service='captcha_ai'):
    root = Path(directory)

    class CrashAPI(Session):
        def post(self, url, **options):
            with (root/'fake-provider-posts.jsonl').open('a', encoding='utf-8') as output:
                output.write(json.dumps({'target': options.get('data', {}).get('pageurl', 'fiverr'),
                                         'task_id': 'old-id' if service == 'captcha_ai' else 'px_old'})+'\n')
                output.flush()
                os.fsync(output.fileno())
            if before_reply:
                os._exit(25)
            return Response({'status': 1, 'request': 'old-id'} if service == 'captcha_ai'
                            else {'task_id': 'px_old', 'status': 'pending'})

        def get(self, url, **options):
            os._exit(23)

    clock = Clock()
    solver_type = CaptchaAISolver if service == 'captcha_ai' else ImpulseSolver
    target = 'https://www.upwork.com/jobs/original' if service == 'captcha_ai' else 'https://www.fiverr.com/original'
    solver_type('fixture', session=CrashAPI(), state_dir=root,
                    clock=clock, sleep=clock.sleep).solve(target,
                        'http://fixture:password@proxy.example:8080')


class ProcessRestartTests(ResilienceFixture):
    def test_crash_releases_os_lock_and_fresh_client_starts_only_independent_task(self):
        context = multiprocessing.get_context('spawn')
        child = context.Process(target=crash_after_accepted_post, args=(str(self.root),))
        child.start()
        try:
            child.join(30)
            self.assertFalse(child.is_alive())
            self.assertEqual(child.exitcode, 23)
        finally:
            if child.is_alive():
                child.terminate()
            child.join(10)
        marker = self.root/'parallel/slot-0.json'
        old = json.loads(marker.read_bytes())
        self.assertEqual(old['status'], 'pending')
        self.assertEqual(old['task_id'], 'old-id')
        self.assertEqual(len(old['attempt_id']), 32)
        api = Session([Response({'status': 1, 'request': 'new-id'})],
                      [Response({'status': 1, 'result': 'new-cookie', 'user_agent': 'New'})])
        result = self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/jobs/new',
                   'http://new-lease:password@proxy.example:8080')
        self.assertEqual(result['cookies'], {'cf_clearance': 'new-cookie'})
        self.assertEqual([method for method, _, _ in api.calls], ['post', 'get'])
        self.assertEqual(api.calls[1][2]['params']['id'], 'new-id')
        self.assertEqual(api.calls[0][2]['data']['pageurl'], 'https://www.upwork.com/jobs/new')
        self.assertEqual(len((self.root/'fake-provider-posts.jsonl').read_text().splitlines()), 1)
        original = next(self.root.glob('unknown-outcomes/*/original.json'))
        self.assertEqual(json.loads(original.read_bytes())['task_id'], 'old-id')

    def test_impulse_process_restart_discards_old_lease_artifacts(self):
        child = multiprocessing.get_context('spawn').Process(
            target=crash_after_accepted_post, args=(str(self.root),False,'the_impulse'))
        child.start()
        try:
            child.join(30)
            self.assertFalse(child.is_alive())
            self.assertEqual(child.exitcode,23)
        finally:
            if child.is_alive():
                child.terminate()
            child.join(10)
        marker = self.root/'parallel/slot-0.json'
        old = json.loads(marker.read_bytes())
        self.assertEqual(old['task_id'],'px_old')
        api = Session([Response({'task_id':'px_new','status':'ready','cookies':{'_px3':'new-cookie'},'user_agent':'New'})],
                      [Response({'task_id':'px_old','status':'ready','cookies':{'_px3':'old-cookie'},'user_agent':'Old'})])
        new_proxy = 'http://new-lease:password@proxy.example:8080'
        result = self.solver(ImpulseSolver,api).solve('https://www.fiverr.com/new',new_proxy)
        self.assertEqual(result['cookies'],{'_px3':'new-cookie'})
        self.assertEqual([method for method,_,_ in api.calls],['post'])
        self.assertEqual(api.calls[0][2]['json']['proxy'],new_proxy)
        journal = json.loads(next(self.root.glob('unknown-outcomes/*/record.json')).read_bytes())
        self.assertEqual(journal['outcome'], 'unknown')
        self.assertNotIn('old-cookie',json.dumps(journal))

    def test_crash_before_post_reply_stays_unknown_and_new_request_can_submit(self):
        child = multiprocessing.get_context('spawn').Process(
            target=crash_after_accepted_post, args=(str(self.root), True))
        child.start()
        try:
            child.join(30)
            self.assertFalse(child.is_alive())
            self.assertEqual(child.exitcode, 25)
        finally:
            if child.is_alive():
                child.terminate()
            child.join(10)
        marker = self.root/'parallel/slot-0.json'
        original = marker.read_bytes()
        state = json.loads(original)
        self.assertEqual(state['status'], 'submitting')
        self.assertNotIn('task_id', state)
        api = Session([Response({'status': 1, 'request': 'new-id'})],
                      [Response({'status': 1, 'result': 'new', 'user_agent': 'New'})])
        self.solver(CaptchaAISolver, api).solve('https://www.upwork.com/jobs/new', self.proxy)
        self.assertEqual([method for method,_,_ in api.calls], ['post', 'get'])
        self.assertEqual(next(self.root.glob('unknown-outcomes/*/original.json')).read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
