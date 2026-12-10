"""Tor's adapter: a stock of circuits, each one route of provider ``tor``.

Tor's HTTP tunnel port gives every proxy user name its own circuit (``IsolateSOCKSAuth``
in ``container.torrc``), wherever the connection comes from (``NoIsolateClientAddr``):
this adapter and the route provider reach the same circuit by the same name. So a route
is one user name. The adapter observes the circuit's exit IP through it, names the route
by that exit (``tor-198-51-100-10``) and sends it with the exit and an end:

- a new circuit whose exit is already a route is dropped: exits that repeat are one route;
- Tor builds a new circuit for new connections once one is older than
  ``MaxCircuitDirtiness`` (1800 s), so a route ends ``MAX_SECONDS`` after its exit was
  first seen, and a successor is built ``RENEW_SECONDS`` before that;
- every ``RECHECK_SECONDS`` each circuit's exit is observed again. A circuit whose exit
  changed (Tor rebuilt a failed one) is dropped. The route provider stops listing it on
  its own check before that, since the route is pinned to its exit.

The route provider then checks, lists and proxies these routes like any other. Whether
a site's solver may use a Tor route is the site's rule (D-124); which destinations go to
Tor first is the route provider's choice (D-153, D-155).
"""
import asyncio
import secrets
import threading
import time

from request_gateway.route_provider.network import observe_ip

PORT = 19051
CIRCUITS = 6
MAX_SECONDS = 1500
RENEW_SECONDS = 300
RECHECK_SECONDS = 120
TICK_SECONDS = 5.0
OBSERVE_SECONDS = 35


def route_id(address):
    """A route's id by its exit IP: an exit a site refused stays excluded by it."""
    return 'tor-' + address.replace(':', '-').replace('.', '-')


class Circuit:
    """One circuit: its proxy user name and password, its exit and its end."""

    def __init__(self, user, password, exit_ip, seen_at, max_seconds):
        self.user, self.password, self.exit_ip = user, password, exit_ip
        self.checked_at = seen_at
        self.ends = seen_at + max_seconds

    @property
    def id(self):
        return route_id(self.exit_ip)

    def upstream(self, address):
        return f'http://{self.user}:{self.password}@{address}'


class TorCircuits:
    """Keep ``count`` circuits with different exits and give them as routes."""

    def __init__(self, host, *, port=PORT, local=None, count=CIRCUITS, max_seconds=MAX_SECONDS,
                 renew_seconds=RENEW_SECONDS, recheck_seconds=RECHECK_SECONDS,
                 observe=None, clock=time.time, log=None):
        self.address = f'{host}:{port}'          # how the route provider reaches Tor
        self.local = local or f'127.0.0.1:{port}'  # how this adapter reaches it
        self.count, self.max_seconds = count, max_seconds
        self.renew_seconds, self.recheck_seconds = renew_seconds, recheck_seconds
        self.observe = observe or self.observe_exit
        self.clock = clock
        self.log = log or (lambda event, **fields: None)
        self.circuits = {}   # route id -> Circuit
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = None
        self.failures = 0

    @staticmethod
    async def observe_exit(upstream):
        return await asyncio.wait_for(observe_ip(upstream), OBSERVE_SECONDS)

    def routes(self):
        """The routes now, in the shape the route provider takes."""
        now = self.clock()
        with self.lock:
            live = sorted((c for c in self.circuits.values() if c.ends > now), key=lambda c: (c.ends, c.id))
        return [{'id': c.id, 'upstream': c.upstream(self.address), 'exit_ip': c.exit_ip,
                 'ends_at': round(c.ends, 3)} for c in live]

    async def tick(self):
        """One round: drop ended circuits, observe old ones again, build up the stock."""
        now = self.clock()
        with self.lock:
            for key, circuit in list(self.circuits.items()):
                if circuit.ends <= now:
                    del self.circuits[key]
            due = [c for c in self.circuits.values() if now - c.checked_at >= self.recheck_seconds]
        if due:
            seen = await asyncio.gather(*(self.observe(c.upstream(self.local)) for c in due),
                                        return_exceptions=True)
            with self.lock:
                for circuit, address in zip(due, seen):
                    if isinstance(address, BaseException):
                        continue   # the route provider's own checks see a failing route
                    circuit.checked_at = self.clock()
                    if address != circuit.exit_ip and self.circuits.get(circuit.id) is circuit:
                        del self.circuits[circuit.id]
                        self.log('circuit_moved')
        with self.lock:
            lasting = sum(1 for c in self.circuits.values() if c.ends - now > self.renew_seconds)
        missing = self.count - lasting
        if missing <= 0:
            return
        fresh = [(secrets.token_hex(8), secrets.token_hex(8)) for _ in range(missing)]
        seen = await asyncio.gather(*(self.observe(f'http://{user}:{password}@{self.local}')
                                      for user, password in fresh), return_exceptions=True)
        added = repeated = failed = 0
        with self.lock:
            for (user, password), address in zip(fresh, seen):
                if isinstance(address, BaseException):
                    failed += 1
                    continue
                circuit = Circuit(user, password, address, self.clock(), self.max_seconds)
                if circuit.id in self.circuits:
                    repeated += 1
                    continue
                self.circuits[circuit.id] = circuit
                added += 1
            total = len(self.circuits)
        if added or repeated:
            self.log('circuits', added=added, repeated=repeated, failed=failed, routes=total)
        if failed and not added:
            self.failures += 1
            if self.failures in (1, 10) or self.failures % 60 == 0:
                self.log('circuits_failing', failed=failed, rounds=self.failures, routes=total)
        else:
            self.failures = 0

    async def run(self, tick=TICK_SECONDS):
        while not self.stopping.is_set():
            try:
                await self.tick()
            except Exception as exc:
                self.log('circuits_error', error=type(exc).__name__)
            await asyncio.to_thread(self.stopping.wait, tick)

    def start(self):
        self.thread = threading.Thread(target=lambda: asyncio.run(self.run()), name='tor-circuits', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
