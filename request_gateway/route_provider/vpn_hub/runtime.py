"""One route provider per state folder: its process lock.

It starts no child process any more, so it owns no process tree.
"""
from pathlib import Path

from request_gateway.shared.files import try_lock


class ProcessLock:
    def __init__(self, state):
        Path(state).mkdir(parents=True, exist_ok=True)
        self.stream = try_lock(Path(state) / 'hub.lock')
        if self.stream is None:
            raise RuntimeError('hub_already_running')

    def close(self):
        self.stream.close()
