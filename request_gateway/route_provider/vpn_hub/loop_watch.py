"""Record what blocks the Hub event loop.

A loop task refreshes a heartbeat every second. A separate watchdog thread
checks it; when the loop has not run for longer than the threshold, the thread
writes every thread's stack once, so the dump shows what the loop is doing
while it is blocked. Recovery is logged with the total stall time. The log is
capped with one rotated copy. It only observes: nothing here touches routes.
"""
import asyncio
from datetime import datetime
import faulthandler
import os
import threading
import time


class LoopWatch:
    def __init__(self, log_path, *, threshold=5.0, interval=1.0,
                 max_bytes=5 * 1024 * 1024, on_stall=None, clock=time.monotonic):
        self.log_path = log_path
        self.threshold, self.interval, self.max_bytes = threshold, interval, max_bytes
        self.on_stall = on_stall
        self.clock = clock
        self.beat = clock()
        self.stalled_since = None
        self.stopped = threading.Event()
        self.thread = None
        self.dumps = 0

    async def heartbeat(self):
        while True:
            self.beat = self.clock()
            await asyncio.sleep(self.interval)

    def start(self):
        """Start the watchdog thread and return the loop heartbeat task."""
        self.beat = self.clock()
        self.thread = threading.Thread(target=self.watch, name='hub-loop-watch', daemon=True)
        self.thread.start()
        return asyncio.create_task(self.heartbeat())

    def close(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(2)

    def watch(self):
        while not self.stopped.wait(self.interval):
            self.check()

    def check(self):
        lag = self.clock() - self.beat
        if lag > self.threshold:
            if self.stalled_since is None:
                self.stalled_since = self.beat
                self._dump(lag)
        elif self.stalled_since is not None:
            total = self.beat - self.stalled_since
            self.stalled_since = None
            self._write(f'===== {datetime.now().isoformat(timespec="seconds")} loop recovered '
                        f'after about {total:.1f}s\n')

    def _rotate(self):
        try:
            if os.path.getsize(self.log_path) >= self.max_bytes:
                os.replace(self.log_path, str(self.log_path) + '.1')
        except FileNotFoundError:
            pass

    def _write(self, text):
        # Recovery lines are tiny and stay next to their dump; rotation happens before dumps.
        try:
            with open(self.log_path, 'a', encoding='utf-8') as handle:
                handle.write(text)
        except OSError:
            pass

    def _dump(self, lag):
        try:
            self._rotate()
            with open(self.log_path, 'a', encoding='utf-8') as handle:
                handle.write(f'===== {datetime.now().isoformat(timespec="seconds")} loop stalled '
                             f'{lag:.1f}s; all thread stacks:\n')
                handle.flush()
                faulthandler.dump_traceback(file=handle, all_threads=True)
                handle.write('\n')
            self.dumps += 1
        except OSError:
            pass
        if self.on_stall is not None:
            try:
                self.on_stall(lag)
            except Exception:
                pass
