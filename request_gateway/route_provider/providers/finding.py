"""Finding routes: the one task of a provider's adapter.

A provider passes on everything it finds; its strength is how well its adapter finds
routes. A provider whose routes can
grow gives its container an adapter built on ``Finder`` (``supervisor.Plan.adapter``):

- it looks for more routes in a thread, its provider's own way (``look()``): ``first``
  seconds after the container starts, then every ``interval`` seconds, and again in
  ``RETRY_SECONDS`` after a look that failed. With ``interval`` 0 it looks only while
  it knows nothing;
- what it found and when it looks next stay in ``finder.json`` in its state folder, so
  a restarted container serves the same routes at once and does not look again before
  its time;
- it never drops what it found: a route that stops working is the route provider's to
  stop listing, by its own checks;
- ``clients()`` and ``routes()`` give the processes and the routes for all it knows: the
  supervisor runs the one and sends the other.
"""
import json
from pathlib import Path
import threading
import time

from request_gateway.route_provider.providers import supervisor
from request_gateway.shared.files import write_atomic

RETRY_SECONDS = 300.0
WAIT_SECONDS = 5.0


class Finder:
    """Look for a provider's routes now and then, and remember what was found."""

    def __init__(self, provider, state_dir, *, interval, first=0.0, clock=time.time):
        self.provider = provider
        self.state_file = Path(state_dir) / 'finder.json'
        self.interval = max(0.0, float(interval))
        self.clock = clock
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = None
        saved = self.read()
        found = saved.get('found')
        self.found = [item for item in found if self.valid(item)] if isinstance(found, list) else []
        next_at = saved.get('next_at')
        if isinstance(next_at, bool) or not isinstance(next_at, (int, float)):
            next_at = self.clock() + first
        self.next_at = float(next_at)

    def read(self):
        try:
            saved = json.loads(self.state_file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return saved if isinstance(saved, dict) else {}

    def save(self):
        with self.lock:
            state = {'found': list(self.found), 'next_at': round(self.next_at, 3)}
        write_atomic(self.state_file, json.dumps(state, indent=1) + '\n', mode=0o644)

    def valid(self, item):
        """Whether a saved item is one this provider could have found."""
        return isinstance(item, str) and bool(item)

    def found_now(self):
        with self.lock:
            return list(self.found)

    def known(self):
        """All the adapter serves: by default what it found. ``due`` and ``look_once``
        go by it, so an adapter given routes to start with does not look while it
        has nothing found."""
        return self.found_now()

    def due(self, now):
        if now < self.next_at:
            return False
        return self.interval > 0 or not self.known()

    def look(self):
        """Look once, the provider's way; return what may be added, within its limits."""
        raise NotImplementedError

    def grew(self, new):
        """Called after ``new`` items were added, before the next ``routes()``."""

    def look_once(self):
        try:
            seen = self.look()
            error = None
        except Exception as exc:
            seen, error = [], f'{type(exc).__name__}: {exc}'[:200]
        known = set(self.known())
        new = []
        for item in seen:
            if self.valid(item) and item not in known and item not in new:
                new.append(item)
        with self.lock:
            self.found.extend(new)
            pause = RETRY_SECONDS if error is not None or not self.interval else self.interval
            self.next_at = self.clock() + pause
        if new:
            self.grew(new)
        self.save()
        if error is not None:
            supervisor.log(self.provider, 'look_failed', error=error, retry_in=RETRY_SECONDS)
        else:
            supervisor.log(self.provider, 'looked', new=len(new), known=len(self.known()))
        return new

    def run(self):
        while not self.stopping.is_set():
            if self.due(self.clock()):
                self.look_once()
            self.stopping.wait(WAIT_SECONDS)

    def start(self):
        self.thread = threading.Thread(target=self.run, name=f'{self.provider}-finder', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            # A look may run a while (Opera's scan): the thread ends with the container.
            self.thread.join(timeout=2)
