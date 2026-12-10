"""Local receipt durability regressions; fake APIs only, no canonical state mutation."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from request_gateway.human_emulator.errors import SolverUnsettled
from request_gateway import CaptchaAISolver

from tests.unit.human_emulator.test_solvers import Clock, Response, Session


class StatePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'parallel' / 'slot-0.json'
        self.clock = Clock()
        self.handles = []
        self.addCleanup(lambda: [handle.close() for handle in self.handles])

    def solver(self, api):
        return CaptchaAISolver('fake-key', session=api, state_dir=self.root,
            clock=self.clock, sleep=self.clock.sleep)

    def api(self, release_after=None):
        parent = self
        class API(Session):
            def post(self, url, **kwargs):
                handle = parent.path.open('rb')
                parent.handles.append(handle)
                if release_after is not None:
                    timer = threading.Timer(release_after, handle.close)
                    timer.start()
                    parent.addCleanup(timer.join)
                return super().post(url, **kwargs)
        return API([Response({'status': 1, 'request': 'fake_task_123'})],
            [Response({'status': 1, 'result': 'fake-clearance', 'user_agent': 'Fake Agent'})])

    @unittest.skipUnless(os.name == 'nt', 'Actual Windows sharing semantics')
    def test_brief_monitor_read_does_not_lose_accepted_id_or_repeat_post(self):
        api = self.api(release_after=.025)
        result = self.solver(api).solve('https://www.upwork.com/', 'http://fake:fake@proxy.example:80')
        self.assertEqual(result['cookies'], {'cf_clearance': 'fake-clearance'})
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved['status'], saved['task_id']), ('terminal', 'fake_task_123'))
        self.assertEqual(sum(method == 'post' for method, *_ in api.calls), 1)

    @unittest.skipUnless(os.name == 'nt', 'Actual Windows sharing semantics')
    def test_persistent_monitor_read_keeps_receipt_and_allows_later_independent_request(self):
        api = self.api()
        solver = self.solver(api)
        with self.assertRaisesRegex(SolverUnsettled, '^solver_state_replace_failed$') as raised:
            solver.solve('https://www.upwork.com/', 'http://fake:fake@proxy.example:80')
        self.assertEqual(json.loads(self.path.read_text())['status'], 'submitting')
        receipts = list(self.root.glob('parallel/slot-0-recovery-*.tmp'))
        self.assertEqual(len(receipts), 1)
        receipt = json.loads(receipts[0].read_text())
        self.assertEqual((receipt['status'], receipt['task_id']), ('pending', 'fake_task_123'))
        self.assertEqual(raised.exception.task_id, 'fake_task_123')
        self.assertEqual(raised.exception.local_failure['operation'], '_write')
        self.assertIn(raised.exception.local_failure['winerror'], (5, 32, 33))
        for handle in self.handles:
            handle.close()
        api.posts.append(Response({'status': 0, 'request': 'ERROR_ZERO_BALANCE'}))
        # The fake observer reopens its rb handle on this new POST too, so its
        # new terminal write fails independently; the new POST still occurred.
        with self.assertRaisesRegex(SolverUnsettled, 'solver_state_replace_failed'):
            solver.solve('https://www.upwork.com/', 'http://fake:fake@proxy.example:80')
        self.assertEqual(sum(method == 'post' for method, *_ in api.calls), 2)
        for secret in ('fake-key', 'fake-clearance', 'Fake Agent', 'proxy.example'):
            self.assertNotIn(secret, receipts[0].read_text())

    def test_nonstring_provider_rejection_is_typed_unknown_not_local_typeerror(self):
        for payload in ({}, [], {'private': 'fake-key'}):
            with self.subTest(payload_type=type(payload).__name__):
                api = Session([Response({'status': 0, 'request': payload})])
                self.path.unlink(missing_ok=True)
                with self.assertRaisesRegex(SolverUnsettled, '^captchaai_response_unrecognized$'):
                    self.solver(api).solve('https://www.upwork.com/', 'http://fake:fake@proxy.example:80')
                self.assertEqual(json.loads(self.path.read_text())['status'], 'submitting')
                self.assertEqual(len(api.calls), 1)

    def test_unexpected_local_failure_exposes_only_structured_diagnostics(self):
        api = Session([Response({'status': 1, 'request': 'fake_task_123'})])
        with patch.object(CaptchaAISolver, '_api_result', side_effect=TypeError('fake-key private-proxy')):
            with self.assertRaisesRegex(SolverUnsettled, '^solver_local_state_or_result_unknown$') as raised:
                self.solver(api).solve('https://www.upwork.com/', 'http://fake:fake@proxy.example:80')
        self.assertEqual(raised.exception.local_failure['error_type'], 'TypeError')
        self.assertNotIn('fake-key', json.dumps(raised.exception.local_failure))
        self.assertNotIn('private-proxy', json.dumps(raised.exception.local_failure))


if __name__ == '__main__':
    unittest.main()
