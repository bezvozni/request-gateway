"""Keep one provider's clients running inside that provider's own container, and send
its routes to the route provider.

Every provider folder has a ``container.py`` that only decides what to run: it
returns a ``Plan`` with the client processes and the routes they serve. A provider
whose routes change while it runs also gives an adapter that keeps them: Tor's
circuits, and the adapters that find more routes (``finding.py``). This module does
the rest, the same way for every provider:

- writes the files the clients need (``Client.files``, mode 0600);
- runs the plan's clients and the ones the adapter asks for now: starts a new one,
  stops one no longer asked for, and restarts a client that exits, after a pause that
  grows from 5 s to 60 s (a client that ran over two minutes starts again
  from 5 s);
- sends the provider's whole list of routes to the route provider
  (``PUT {ROUTES_URL}/v1/providers/<provider>/routes``): at once when the list
  changes, and every ``PUSH_SECONDS`` anyway. The route provider keeps nothing on
  disk and forgets a provider it has not heard from for a minute, so a restarted
  route provider has every list back within ``PUSH_SECONDS``. On stop the provider
  sends nothing, so a restart keeps its routes;
- marks the container ready with ``READY_FILE`` (the compose healthcheck) and
  removes the mark when it stops.

``python -m <provider package>.container --plan`` prints what the container
would run and checks that its programs are installed, without starting anything.

Environment (compose sets it):
  PROVIDER_HOST  hostname the route provider uses to reach this container (default: the service name)
  ROUTES_URL     the route provider's API (default: http://routes:18889)
  STATE_DIR      this provider's persistent state (default: /var/lib/provider)
  READY_FILE     the ready mark (default: /tmp/provider.ready)
"""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

from request_gateway.shared import http_json, jsonlog
from request_gateway.shared.files import write_atomic

FIRST_PAUSE = 5.0
LONGEST_PAUSE = 60.0
STEADY_SECONDS = 120.0
TICK_SECONDS = 2.0
# The route provider forgets a provider after 60 s of silence (vpn_hub/routes.py).
PUSH_SECONDS = 15.0
RETRY_SECONDS = 5.0
PUSH_TIMEOUT = 5.0


@dataclass
class Client:
    """One process a provider keeps running."""
    name: str
    command: list
    cwd: Path | None = None
    log: Path | None = None
    files: dict = field(default_factory=dict)
    # True: the client's output goes to the container's own log instead of a file.
    stdout: bool = False


@dataclass
class Plan:
    """What a provider's container runs and which routes that serves.

    ``routes``: ``{"id", "upstream"}`` and optionally ``"pool"``, ``"exit_ip"`` (the exit
    the provider found: the route is listed only on it) and ``"ends_at"``.
    ``adapter``: an object with ``start()``, ``routes()`` and ``stop()`` for routes that
    change while the container runs; ``routes()`` gives them in the same shape. It may
    also have ``clients()``: the clients it wants running now, besides the plan's."""
    clients: list = field(default_factory=list)
    routes: list = field(default_factory=list)
    start_gap: float = 0.0
    adapter: object = None


@dataclass(frozen=True)
class Place:
    """Where this container is reachable, where it sends its routes and keeps its files."""
    host: str
    routes_url: str
    state_dir: Path
    ready_file: Path = Path('/tmp/provider.ready')

    @property
    def logs(self):
        return self.state_dir / 'logs'


def place(host, env=None):
    env = os.environ if env is None else env
    return Place(
        host=env.get('PROVIDER_HOST', '').strip() or host,
        routes_url=(env.get('ROUTES_URL', '').strip() or 'http://routes:18889').rstrip('/'),
        state_dir=Path(env.get('STATE_DIR', '').strip() or '/var/lib/provider'),
        ready_file=Path(env.get('READY_FILE', '').strip() or '/tmp/provider.ready'),
    )


def log(provider, event, **fields):
    jsonlog.emit({'provider': provider, 'event': event, **fields}, ensure_ascii=False)


def plan_clients(plan):
    """The clients to run now: the plan's and the ones its adapter asks for."""
    wanted = getattr(plan.adapter, 'clients', None)
    return [*plan.clients, *(wanted() if wanted is not None else ())]


def plan_routes(plan):
    """The provider's whole current list: the plan's routes and its adapter's."""
    return [*plan.routes, *(plan.adapter.routes() if plan.adapter is not None else ())]


def missing_programs(plan):
    return sorted({client.command[0] for client in plan_clients(plan) if shutil.which(client.command[0]) is None})


class Running:
    """One client process and when it may start again after it exits."""

    def __init__(self, client, spawn=subprocess.Popen):
        self.client = client
        self.spawn = spawn
        self.process = None
        self.pause = FIRST_PAUSE
        self.next_start = None
        self.restarts = 0
        self.started_at = 0.0
        self.output = None

    def start(self, now):
        client = self.client
        if client.cwd:
            client.cwd.mkdir(parents=True, exist_ok=True)
        self.close_output()
        stdout = None if client.stdout else subprocess.DEVNULL
        if client.log:
            client.log.parent.mkdir(parents=True, exist_ok=True)
            self.output = stdout = client.log.open('ab')
        self.process = self.spawn(
            client.command,
            cwd=str(client.cwd) if client.cwd else None,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.STDOUT,
        )
        self.started_at = now

    def tick(self, now):
        """Restart an exited client once its pause is over; return what happened, if anything."""
        if self.process is None or self.process.poll() is None:
            return None
        if self.next_start is None:
            if now - self.started_at > STEADY_SECONDS:
                self.pause = FIRST_PAUSE
            self.next_start = now + self.pause
            return {'event': 'client_exited', 'name': self.client.name,
                    'code': self.process.returncode, 'retry_in': round(self.pause, 1)}
        if now < self.next_start:
            return None
        self.restarts += 1
        self.pause = min(LONGEST_PAUSE, self.pause * 2)
        self.next_start = None
        self.start(now)
        return {'event': 'client_restarted', 'name': self.client.name, 'restarts': self.restarts}

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.close_output()

    def close_output(self):
        if self.output is not None:
            try:
                self.output.close()
            except OSError:
                pass
            self.output = None


class Pusher:
    """Send a provider's routes to the route provider: when they change, and every
    ``PUSH_SECONDS`` anyway. A failed send is logged once and tried again after
    ``RETRY_SECONDS``."""

    def __init__(self, provider, routes_url, *, send=None):
        self.provider = provider
        self.url = f"{routes_url.rstrip('/')}/v1/providers/{provider}/routes"
        self.send = send or self.put
        self.sent = None      # the list the route provider has, as far as we know
        self.due = 0.0        # when to send anyway
        self.failing = None   # why the last send failed

    def put(self, routes, timeout=PUSH_TIMEOUT):
        request = urllib.request.Request(self.url, data=json.dumps({'routes': routes}).encode(),
                                         method='PUT', headers={'Content-Type': 'application/json'})
        opener = http_json.opener()
        try:
            with opener.open(request, timeout=timeout) as response:
                return json.loads(response.read() or b'{}')
        except urllib.error.HTTPError as exc:
            # The route provider's reason, such as invalid_upstream: never the routes.
            try:
                reason = json.loads(exc.read() or b'{}').get('error')
            except ValueError:
                reason = None
            finally:
                exc.close()
            raise RuntimeError(f'HTTP {exc.code} {reason or ""}'.strip()) from None

    def push(self, routes, now):
        """Send ``routes`` when they changed or a send is due; True when sent."""
        if routes == self.sent and now < self.due:
            return False
        try:
            self.send(routes)
        except Exception as exc:
            error = f'{type(exc).__name__}: {exc}'[:200]
            if error != self.failing:
                log(self.provider, 'routes_push_failed', error=error, routes=len(routes))
            self.failing, self.sent, self.due = error, None, now + RETRY_SECONDS
            return False
        if self.failing is not None or routes != self.sent:
            log(self.provider, 'routes_pushed', routes=len(routes))
        self.failing, self.sent, self.due = None, routes, now + PUSH_SECONDS
        return True


class Supervisor:
    """Keep a provider's clients running and its routes sent until asked to stop."""

    def __init__(self, provider, plan, where, *, spawn=subprocess.Popen, clock=time.monotonic,
                 sleep=time.sleep, pusher=None):
        self.provider = provider
        self.plan = plan
        self.where = where
        self.clock = clock
        self.sleep = sleep
        self.spawn = spawn
        self.running = {}   # client name -> Running
        self.pusher = pusher or Pusher(provider, where.routes_url)
        self.stopping = False

    @property
    def ready_file(self):
        return self.where.ready_file

    def routes(self):
        return plan_routes(self.plan)

    def reconcile(self):
        """Run exactly the clients wanted now: start the new ones, stop the ones no
        longer wanted, and restart one whose command or files changed."""
        wanted = {}
        for client in plan_clients(self.plan):
            wanted.setdefault(client.name, client)
        for name in [name for name, item in self.running.items()
                     if name not in wanted or item.client != wanted[name]]:
            self.running.pop(name).stop()
            log(self.provider, 'client_stopped', name=name)
        for name, client in wanted.items():
            if self.stopping:
                return
            if name in self.running:
                continue
            for path, content in client.files.items():
                write_atomic(path, content, mode=0o600)
            item = Running(client, self.spawn)
            item.start(self.clock())
            self.running[name] = item
            if self.plan.start_gap:
                self.sleep(self.plan.start_gap)

    def start(self):
        self.ready_file.unlink(missing_ok=True)
        self.where.state_dir.mkdir(parents=True, exist_ok=True)
        log(self.provider, 'starting', routes=len(self.plan.routes), clients=len(self.plan.clients),
            adapter=type(self.plan.adapter).__name__ if self.plan.adapter is not None else None)
        self.reconcile()
        if self.stopping:
            return
        if self.plan.adapter is not None:
            self.plan.adapter.start()
            self.reconcile()
        write_atomic(self.ready_file, 'ready\n', mode=0o644)
        log(self.provider, 'ready', clients=len(self.running))
        self.pusher.push(self.routes(), self.clock())

    def tick(self):
        self.reconcile()
        now = self.clock()
        for item in self.running.values():
            event = item.tick(now)
            if event:
                log(self.provider, **event)
        self.pusher.push(self.routes(), now)

    def stop(self):
        self.ready_file.unlink(missing_ok=True)
        if self.plan.adapter is not None:
            self.plan.adapter.stop()
        for item in self.running.values():
            item.stop()
        # No empty list: a restart or a deploy with the same settings keeps its routes and the
        # sessions on them, as the route files did. A provider that stays down is forgotten
        # after a minute of silence, and its routes are unhealthy before that.
        log(self.provider, 'stopped')

    def run(self):
        def ask_to_stop(signum, _frame):
            self.stopping = True
            log(self.provider, 'stopping', signal=signum)

        signal.signal(signal.SIGTERM, ask_to_stop)
        signal.signal(signal.SIGINT, ask_to_stop)
        try:
            self.start()
            while not self.stopping:
                self.tick()
                self.sleep(TICK_SECONDS)
        finally:
            self.stop()


def main(provider, host, build, argv=None):
    """Entry point of every provider's ``container.py``."""
    argv = sys.argv[1:] if argv is None else argv
    where = place(host)
    plan = build(os.environ, where)
    missing = missing_programs(plan)
    if '--plan' in argv:
        print(json.dumps({
            'provider': provider,
            'clients': [client.name for client in plan_clients(plan)],
            'routes': plan_routes(plan),
            'adapter': type(plan.adapter).__name__ if plan.adapter is not None else None,
            'routes_url': where.routes_url,
            'missing_programs': missing,
        }, indent=2))
        return 1 if missing else 0
    if missing:
        log(provider, 'programs_missing', programs=missing)
        return 1
    Supervisor(provider, plan, where).run()
    return 0
