import asyncio
import json
import math
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time

# Operator deadlines for the complete DNS/connect/407 check and its freshness.
# These are not vendor limits or usage quotas.
HEALTH_TIMEOUT_SECONDS = 10.0
HEALTH_FRESHNESS_SECONDS = 30.0
_HEALTH_ERRORS = frozenset({
    'external_endpoint_unchecked', 'external_bridge_unavailable',
    'external_dns_unavailable', 'external_endpoint_timeout',
    'external_endpoint_not_proxy', 'external_endpoint_unreachable',
    'external_endpoint_stale',
})


class PinggyTunnel:
    def __init__(self, state, local_port, config):
        self.state, self.local_port, self.config = Path(state), local_port, config
        self.process = self.log = None
        self.host = self.port = None
        self.stopping = threading.Event()
        self.health_error = 'external_endpoint_unchecked'
        self._health_checked = self._health_endpoint = None
        self._health_task = self._health_resolver = None
        self._resolver_endpoint = None

    def alive(self):
        return bool(self.host and self.process is not None and self.process.poll() is None
                    and not self.stopping.is_set())

    def ready(self):
        return bool(self.alive() and self.health_error is None and
                    self._health_endpoint == (self.process, self.host, self.port) and
                    self._health_checked is not None and
                    0 <= time.monotonic()-self._health_checked <= HEALTH_FRESHNESS_SECONDS)

    def health_status(self):
        """Read-only readiness diagnostics without endpoint or process identity."""
        alive, ready = self.alive(), self.ready()
        age = None if self._health_checked is None else time.monotonic()-self._health_checked
        error = self.health_error
        if error is not None and (not isinstance(error, str) or error not in _HEALTH_ERRORS):
            error = 'external_endpoint_unreachable'
        if error is None and not ready:
            if not alive:
                error = 'external_bridge_unavailable'
            elif self._health_endpoint != (self.process, self.host, self.port) or age is None:
                error = 'external_endpoint_unchecked'
            else:
                error = 'external_endpoint_stale'
        return dict(ready=ready, alive=alive, error=error,
                    age_seconds=None if age is None else max(0.0, age),
                    checking=self._health_task is not None and not self._health_task.done())

    async def refresh_health(self):
        """One bounded system-DNS/unauthenticated-proxy check, never a target request."""
        if self._health_task is None or self._health_task.done():
            self._health_task = asyncio.create_task(self._refresh_health())
        task = self._health_task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.health_error = 'external_endpoint_unchecked'
                self._health_checked = None
                raise
            return False

    async def _refresh_health(self):
        endpoint = (self.process, self.host, self.port)
        try:
            error = await self._probe_endpoint()
        except Exception:
            error = 'external_endpoint_unreachable'
        if endpoint != (self.process, self.host, self.port) or not self.alive():
            error = 'external_bridge_unavailable'
        self.health_error = error
        self._health_endpoint, self._health_checked = endpoint, time.monotonic()
        return self.ready()

    async def _probe_endpoint(self):
        if not self.alive():
            return 'external_bridge_unavailable'
        loop = asyncio.get_running_loop()
        endpoint = (self.host, self.port)
        deadline = time.monotonic()+HEALTH_TIMEOUT_SECONDS
        # System getaddrinfo may outlive cancellation in its executor thread.
        # Keep that one resolution until it actually ends; never pile up retries.
        resolver = self._health_resolver
        if resolver is not None and self._resolver_endpoint != endpoint:
            if not resolver.done():
                return 'external_dns_unavailable'
            self._health_resolver = resolver = None
        if resolver is None:
            resolver = asyncio.create_task(loop.getaddrinfo(*endpoint, type=socket.SOCK_STREAM))
            resolver.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            self._health_resolver, self._resolver_endpoint = resolver, endpoint
        try:
            addresses = await asyncio.wait_for(asyncio.shield(resolver), HEALTH_TIMEOUT_SECONDS)
        except socket.gaierror:
            return 'external_dns_unavailable'
        except asyncio.TimeoutError:
            return 'external_endpoint_timeout'
        except OSError:
            return 'external_dns_unavailable'
        finally:
            if resolver.done() and self._health_resolver is resolver:
                self._health_resolver = None
        for family, _, _, _, address in addresses:
            writer = None
            try:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    return 'external_endpoint_timeout'
                reader, writer = await asyncio.wait_for(asyncio.open_connection(
                    address[0], address[1], family=family, limit=4096), remaining)
                writer.write(b'CONNECT vpn-hub-health.invalid:443 HTTP/1.1\r\n'
                             b'Host: vpn-hub-health.invalid:443\r\nConnection: close\r\n\r\n')
                await asyncio.wait_for(writer.drain(), max(.001, deadline-time.monotonic()))
                head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'),
                                              max(.001, deadline-time.monotonic()))
                lines = head.lower().split(b'\r\n')
                if (len(head) <= 4096 and lines[0].split()[:2] == [b'http/1.1', b'407'] and
                        b'proxy-authenticate: basic realm="vpn hub"' in lines):
                    return None
                return 'external_endpoint_not_proxy'
            except asyncio.TimeoutError:
                return 'external_endpoint_timeout'
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
                return 'external_endpoint_not_proxy'
            except OSError:
                pass
            finally:
                if writer is not None:
                    writer.close()
                    try:
                        await asyncio.wait_for(writer.wait_closed(), .5)
                    except (OSError, asyncio.TimeoutError):
                        pass
        return 'external_endpoint_unreachable'

    def destination(self):
        """Pinggy Pro with the account token: no time limit, one persistent TCP port.

        There is no anonymous Free fallback: its tunnel ends every 60 minutes and changes address,
        which cut every grant short. Without a token the external entry stays off."""
        token = self.config.get('token')
        if not token:
            raise RuntimeError('pinggy_token_missing')
        return f"{token}+tcp@{self.config.get('ssh_host', 'pro.pinggy.io')}"

    def start(self):
        destination = self.destination()
        self.state.mkdir(parents=True, exist_ok=True)
        ssh = shutil.which('ssh')
        if not ssh:
            raise RuntimeError('ssh_not_found')
        log_path = self.state / 'ssh.log'
        self.log = log_path.open('wb')
        command = [ssh, '-T', '-p', str(self.config.get('ssh_port', 443)),
            '-o', 'BatchMode=yes', '-o', 'ExitOnForwardFailure=yes',
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3',
            '-o', 'StrictHostKeyChecking=accept-new',
            '-o', 'UserKnownHostsFile=' + str(self.state / 'known_hosts'),
            '-o', 'ConnectTimeout=15', '-R', f'0:127.0.0.1:{self.local_port}', destination]
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=self.log,
            stderr=self.log, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic() + self.config.get('startup_timeout', 45)
        while time.monotonic() < deadline and not self.stopping.is_set():
            if self.process.poll() is not None:
                break
            text = log_path.read_text(encoding='utf-8', errors='replace')
            for host, port in re.findall(r'tcp://([a-zA-Z0-9.-]+):(\d+)', text):
                if host.endswith(('.pinggy.link', '.pinggy.io')) and 0 < int(port) < 65536:
                    self.host, self.port = host, int(port)
                    (self.state / 'endpoint.json').write_text(json.dumps({
                        'host': host, 'port': self.port}, indent=2), encoding='utf-8')
                    return
            self.stopping.wait(.2)
        self.stop()
        raise RuntimeError('external_bridge_unavailable')

    def stop(self):
        self.stopping.set()
        self.health_error = 'external_endpoint_unchecked'
        self._health_checked = None
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.log:
            self.log.close()
        self.host = self.port = None


def external_health_view(tunnel):
    """The tunnel's health for the Hub API: a closed, read-only projection, None when unreadable."""
    try:
        read = getattr(tunnel, 'health_status', None)
        snapshot = read() if callable(read) else None
        if not isinstance(snapshot, dict):
            return None
        failure = snapshot.get('error')
        age = snapshot.get('age_seconds')
        age = age if type(age) in (int, float) and math.isfinite(age) and age >= 0 else None

        def flag(value):
            return value if type(value) is bool else None
        return {'ready': flag(snapshot.get('ready')), 'alive': flag(snapshot.get('alive')),
                'error': None if failure is None else failure if isinstance(failure, str)
                and failure in _HEALTH_ERRORS else 'error',
                'age_seconds': age, 'checking': flag(snapshot.get('checking'))}
    except Exception:
        return None
