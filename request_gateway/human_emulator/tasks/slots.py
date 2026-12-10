"""Durable solver slots per service, shared by threads and processes on this host.

OS locks distinguish a running task from an abandoned, possibly paid task.
Unlocked unknown outcomes are preserved locally; new independent calls continue.
Active owners still retain their OS locks. Lockfiles are never deleted here.
"""
from contextlib import closing, contextmanager
from pathlib import Path

from request_gateway.human_emulator.errors import SolverError
from request_gateway.human_emulator.tasks.abandoned import preserve_unknown
from request_gateway.shared.files import try_lock


MAX_PARALLEL_SOLVES = 4
# CaptchaAI's thread plan reports 5 threads (getbalance=5, 2026-11-27). Other
# services keep the original conservative local limit.
SERVICE_PARALLEL_SOLVES = {'captcha_ai': 5}


def capacity(service):
    return SERVICE_PARALLEL_SOLVES.get(service, MAX_PARALLEL_SOLVES)


class SolverSlots:
    def __init__(self, root, *, capacity=MAX_PARALLEL_SOLVES):
        self.root = Path(root)
        self.capacity = capacity

    def _reserve(self):
        free = []
        try:
            for index in range(self.capacity):
                path = self.root / 'parallel' / f'slot-{index}.json'
                handle = try_lock(path.with_suffix('.lock'))
                if handle is None:
                    continue
                # Preserve abandoned bytes before this slot can be reused.
                try:
                    preserve_unknown(path, self.root)
                except OSError:
                    # Keep this receipt intact and use another healthy slot.
                    handle.close()
                    continue
                except BaseException:
                    handle.close()
                    raise
                free.append((path, handle))
            return free.pop(0) if free else None
        finally:
            for _, handle in free:
                handle.close()

    @contextmanager
    def claim(self, deadline, clock, sleep):
        (self.root / 'parallel').mkdir(parents=True, exist_ok=True)
        while True:
            if clock() >= deadline:
                raise SolverError('solver_queue_timeout')
            scheduler = try_lock(self.root / 'parallel' / 'scheduler.lock')
            if scheduler is not None:
                with closing(scheduler):
                    slot = self._reserve()
                if slot is not None:
                    path, handle = slot
                    try:
                        yield path
                    finally:
                        handle.close()
                    return
            sleep(min(.05, max(0, deadline - clock())))
