"""Loop stall watchdog: a real blocked loop produces one dump; a healthy loop none."""
import asyncio
from pathlib import Path
import tempfile
import time
import unittest

from request_gateway.route_provider.vpn_hub.loop_watch import LoopWatch


class LoopWatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.log = Path(self.directory.name) / 'loop-stalls.log'
        self.stalls = []

    def run_loop(self, body, **options):
        watch = LoopWatch(self.log, on_stall=self.stalls.append, **options)

        async def main():
            task = watch.start()
            try:
                await body()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                watch.close()

        asyncio.run(main())
        return watch

    def test_blocked_loop_writes_one_dump_with_the_blocking_frame(self):
        async def body():
            await asyncio.sleep(.1)
            time.sleep(.9)  # blocks the loop, as a synchronous call would
            await asyncio.sleep(.3)

        watch = self.run_loop(body, threshold=.3, interval=.05)
        text = self.log.read_text(encoding='utf-8')
        self.assertEqual(watch.dumps, 1)
        self.assertEqual(text.count('loop stalled'), 1)
        self.assertIn('loop recovered after about', text)
        self.assertIn('test_loop_watch.py', text)  # the frame holding the loop
        self.assertEqual(len(self.stalls), 1)
        self.assertGreater(self.stalls[0], .3)

    def test_healthy_loop_writes_nothing(self):
        async def body():
            for _ in range(10):
                await asyncio.sleep(.05)

        watch = self.run_loop(body, threshold=.3, interval=.05)
        self.assertEqual(watch.dumps, 0)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.stalls, [])

    def test_two_separate_stalls_write_two_dumps(self):
        async def body():
            for _ in range(2):
                time.sleep(.5)
                await asyncio.sleep(.3)

        watch = self.run_loop(body, threshold=.2, interval=.05)
        self.assertEqual(watch.dumps, 2)

    def test_log_is_capped_with_one_rotation(self):
        self.log.write_bytes(b'x' * 200)

        async def body():
            time.sleep(.5)
            await asyncio.sleep(.2)

        self.run_loop(body, threshold=.2, interval=.05, max_bytes=100)
        rotated = Path(str(self.log) + '.1')
        self.assertEqual(rotated.read_bytes(), b'x' * 200)
        self.assertIn('loop stalled', self.log.read_text(encoding='utf-8'))

    def test_failing_callback_does_not_stop_the_watchdog(self):
        watch = LoopWatch(self.log, threshold=.1, interval=.05,
                          on_stall=lambda lag: 1 / 0, clock=lambda: 10.0)
        watch.beat = 0.0
        watch.check()
        self.assertEqual(watch.dumps, 1)


if __name__ == '__main__':
    unittest.main()
