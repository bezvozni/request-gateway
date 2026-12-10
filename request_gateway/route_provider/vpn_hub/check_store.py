"""The Hub's record of its route checks: ``state/checks.json``.

Each route's exit IP, ping, speed and health are written there off the event loop
(``storage_io.py``). Routine results are coalesced: the file is rewritten at most once
per ``checks_save_interval`` (15 s by default). ``save_checks`` writes at once, for a
manual check job. At start the Hub reads back the speeds of its config-given routes;
the routes providers send are not kept.
"""
import asyncio
from copy import deepcopy
import json
import time


class CheckStore:
    """Reads and writes ``VPNHub``'s ``state/checks.json``."""

    def load_checks(self):
        """The speeds the last run saved, for the routes given in the config."""
        checks_file = self.state / 'checks.json'
        if checks_file.exists():
            try:
                saved = json.loads(checks_file.read_text(encoding='utf-8'))
                for name, provider in self.providers.items():
                    provider.speed = saved.get(name, {}).get('speed', {})
            except (ValueError, OSError):
                pass

    def schedule_check_save(self):
        # Routine health results: start or join the coalescing writer without
        # waiting for it. The file is rewritten at most once per
        # checks_save_interval instead of after every route check.
        if self.stop_event.is_set():
            return
        self._check_save_revision += 1
        self._start_check_save_task()

    def _start_check_save_task(self):
        task = self._check_save_task
        if task is None or task.done():
            task = asyncio.create_task(self._save_checks_worker())
            self._check_save_task = task
            def done(completed):
                if self._check_save_task is completed:
                    self._check_save_task = None
                if not completed.cancelled():
                    completed.exception()
            task.add_done_callback(done)
        return task

    async def save_checks(self):
        task = self._check_save_task
        if not self.stop_event.is_set():
            self._check_save_urgent = True
            self._check_save_wake.set()
            self._check_save_revision += 1
            task = self._start_check_save_task()
        elif task is None:
            return
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = True
            except Exception:
                if cancelled:
                    raise asyncio.CancelledError from None
                raise
        if cancelled:
            raise asyncio.CancelledError

    async def _save_checks_worker(self):
        while True:
            delay = (self._check_saved_at + max(0.0, float(self.config.get('checks_save_interval', 15)))
                     - time.monotonic())
            if delay > 0 and not self._check_save_urgent and not self.stop_event.is_set():
                self._check_save_wake.clear()
                waiters = [asyncio.create_task(self.stop_event.wait()),
                           asyncio.create_task(self._check_save_wake.wait())]
                try:
                    await asyncio.wait(waiters, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for waiter in waiters:
                        waiter.cancel()
                    await asyncio.gather(*waiters, return_exceptions=True)
            revision = self._check_save_revision
            self._check_save_urgent = False
            # Providers and their nested reports belong to this loop. The
            # writer receives independent values, never changing live dicts.
            saved = {}
            for p in list(self.providers.values()):
                saved[p.id] = deepcopy({'speed': p.speed,
                    'exit_ip': p.exit_ip, 'checked_at': p.checked_at,
                    'latency_ms': p.latency_ms, 'healthy': p.healthy})
                # One route stays atomic; other routes must not hold the
                # network loop behind the entire pool's growing history.
                await asyncio.sleep(0)
            await self.check_storage_io.call(self._write_checks, saved)
            self._check_saved_at = time.monotonic()
            # A route added or removed during the snapshot needs another save.
            if revision == self._check_save_revision and saved.keys() == self.providers.keys():
                return

    def _write_checks(self, saved):
        pending = self.state / 'checks.tmp'
        pending.write_text(json.dumps(saved, separators=(',', ':')), encoding='utf-8')
        pending.replace(self.state / 'checks.json')
