"""The route provider's Hub: routes the providers send, checked, and
handed out to anyone who asks, through one API and one HTTP proxy.

``VPNHub`` is built from its parts: the route table (``routes.py``), the health checks
(``health.py``), their record (``check_store.py``), the proxy (``proxy.py``) and the API
(``api.py``). It holds the state they share and runs them (``run``). ``main`` runs the
Hub; ``python -m request_gateway.route_provider`` calls it with its sources.
``Provider``, ``VPNHubError`` and the route constants stay importable from here.

Nobody holds a route: a client asks for the next one and uses it as it likes. The
solver's way in from the internet, and its grants, belong to the pinggy service.
The route provider runs no process: every provider keeps its clients in its own
container, finds its routes there and sends them here.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import time

from aiohttp import web

from request_gateway.route_provider.network import prepare_tls_context
from request_gateway.route_provider.vpn_hub.api import API
from request_gateway.route_provider.vpn_hub.check_store import CheckStore
from request_gateway.route_provider.vpn_hub.health import HealthChecks
from request_gateway.route_provider.vpn_hub.lifetimes import Lifetimes
from request_gateway.route_provider.vpn_hub.loop_watch import LoopWatch
from request_gateway.route_provider.vpn_hub.proxy import Proxy
from request_gateway.route_provider.vpn_hub.route_stream import RouteStream
from request_gateway.route_provider.vpn_hub.routes import (
    MAX_PUSHED_ROUTES, PROVIDER_GRACE_SECONDS, PROVIDER_NAME, PROVIDER_SILENCE_SECONDS, PUSHED_FIELDS, ROUTE_ID,
    Provider, RouteTable, VPNHubError)
from request_gateway.route_provider.vpn_hub.runtime import ProcessLock
from request_gateway.route_provider.vpn_hub.storage_io import StorageIO
from request_gateway.route_provider.vpn_hub.telemetry import HubTelemetry
from request_gateway.shared import jsonlog
from request_gateway.shared.aio import on_sigterm
from request_gateway.shared.env import tcp_port

__all__ = ['MAX_PUSHED_ROUTES', 'PROVIDER_GRACE_SECONDS', 'PROVIDER_NAME', 'PROVIDER_SILENCE_SECONDS',
           'PUSHED_FIELDS', 'ROOT', 'ROUTE_ID', 'Provider', 'VPNHub', 'VPNHubError', 'main']

ROOT = Path(__file__).resolve().parent


class VPNHub(RouteTable, HealthChecks, CheckStore, Proxy, API):
    def __init__(self, config, root=ROOT, *, sources=None, source_order=None):
        """``sources``: sources besides 'vpn' by name, each the providers whose routes it
        has, such as ``{'tor': ('tor',)}``. Every other route is a 'vpn' one.

        ``source_order(domains)`` is the route provider's choice of sources for a
        request, in order (D-153, D-155)."""
        config = dict(config)
        self.sources = {name: frozenset(providers) for name, providers in (sources or {}).items()}
        self.source_order = source_order
        self.config, self.root = config, Path(root).resolve()
        self.bind_host = (os.environ.get('VPN_HUB_HOST') or config.get('bind_host') or '127.0.0.1').strip()
        self.allow_private_upstreams = (
            bool(config.get('allow_private_upstreams'))
            or os.environ.get('VPN_HUB_ALLOW_PRIVATE_UPSTREAMS', '').strip().lower() in ('1', 'true', 'yes')
        )
        # The port the host reaches the proxy on. Docker publishes it as HUB_PROXY_PORT,
        # which may differ from the port the proxy listens on in its container.
        published = str(os.environ.get('VPN_HUB_PUBLISHED_PROXY_PORT') or config.get('published_proxy_port') or '')
        self.published_proxy_port = tcp_port(published) if published else None
        if published and self.published_proxy_port is None:
            raise ValueError('published_proxy_port_invalid')
        self.state = self.root / 'state'
        self.state.mkdir(parents=True, exist_ok=True)
        self.started_at = time.time()

        self.check_jobs = {}
        self.speed_lock = asyncio.Lock()
        # Routes given in the config, for tests and a local run; the stack has none.
        self.providers = {}
        for item in config.get('providers', []):
            if item['id'] in self.providers:
                raise ValueError('duplicate_provider_id')
            self.validate_provider(item)
            self.providers[item['id']] = Provider(item)
        # The providers that send their routes: name -> {'ids', 'heard_at'}. Kept in
        # memory only: after a restart the providers send their lists again.
        self.pushed = {}
        self.load_checks()
        self.catalog = []
        for folder in sorted((self.root / 'providers').glob('*')):
            info = folder / 'provider.json'
            if info.is_file():
                self.catalog.append(json.loads(info.read_text(encoding='utf-8')))
        # Routes ``next`` gave in the current round, from the lowest ping up.
        self.given = set()
        self.stop_event = asyncio.Event()
        self.tasks = []
        self.api_server = None
        self.api_runner = None
        check_workers = max(1, min(32, int(config.get('check_workers', 8))))
        self.check_semaphore = asyncio.Semaphore(check_workers)
        # A new route's first check has slots of its own: a provider that sends many
        # routes at once does not wait behind the routine checks, nor they behind it.
        self.first_check_semaphore = asyncio.Semaphore(check_workers)
        self.check_storage_io = StorageIO()
        self._check_save_task = None
        self._check_save_revision = 0
        # Routine health results are coalesced; explicit savers stay immediate.
        self._check_save_urgent = False
        self._check_saved_at = 0.0
        self._check_save_wake = asyncio.Event()
        # Client payload bytes since start, by route service.
        self.traffic = {}
        # How long each service's routes live, measured on the stream's comparison.
        self.lifetimes = Lifetimes()
        # The table as a stream for clients that follow it.
        self.route_stream = RouteStream(self.observed_routes)
        # What the shared telemetry sees of the table (D-156).
        self.telemetry = HubTelemetry()

    async def run(self):
        await prepare_tls_context()
        on_sigterm(self.stop_event.set)
        proxy = await asyncio.start_server(self.proxy, self.bind_host, self.config.get('proxy_port', 18888))
        runner = web.AppRunner(self.api_app(), access_log=None)
        try:
            await runner.setup()
            self.api_runner = runner
            await self.ensure_api_listener()
            self.tasks.append(asyncio.create_task(self.api_listener_loop()))
            (self.state / 'process.json').write_text(json.dumps(
                {'pid': os.getpid(), 'started_at': self.started_at, 'cwd': str(Path.cwd())}), encoding='utf-8')
            # A blocked loop cannot report itself; the watchdog thread dumps its stacks.
            self.loop_watch = LoopWatch(self.state / 'loop-stalls.log')
            self.tasks.append(self.loop_watch.start())
            self.tasks.append(asyncio.create_task(self.health_loop()))
            self.tasks.append(asyncio.create_task(self.route_stream.run(self.stop_event)))
            if self.config.get('page_checks', {}).get('enabled'):
                # Page checks left the route provider: say so instead of silently not checking.
                jsonlog.event('hub', 'page_checks_ignored')
            jsonlog.event('hub', 'listening', api_port=self.config.get('api_port', 18889),
                          proxy_port=self.config.get('proxy_port', 18888), providers=len(self.providers))
            while not self.stop_event.is_set():
                self.prune()
                self.telemetry.refresh(self)
                try:
                    await asyncio.wait_for(self.stop_event.wait(), 1)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.stop_event.set()
            # Followers of the table leave first: the API server waits for open requests.
            self.route_stream.close()
            # Shutdown waits on providers; that is not a loop stall.
            if getattr(self, 'loop_watch', None) is not None:
                self.loop_watch.close()
            # Nothing is kept for clients: open connections close with the process.
            proxy.close()
            for route in self.providers.values():
                for writer in tuple(route.writers):
                    writer.close()
            owned_tasks = list(self.tasks)
            check_save = self._check_save_task
            if check_save is not None:
                owned_tasks.append(check_save)
            for task in owned_tasks:
                if task is not check_save:
                    task.cancel()
            await asyncio.gather(*owned_tasks, return_exceptions=True)
            await proxy.wait_closed()
            if self.api_server is not None:
                self.api_server.close()
            await runner.cleanup()
            if self.api_server is not None:
                await self.api_server.wait_closed()


def main(*, sources=None, source_order=None):
    """Run the Hub; the route provider's entry passes its other sources."""
    parser = argparse.ArgumentParser()
    # The stack's config is docker/routes-stack.json (in the image as stack-config.json).
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding='utf-8'))
    lock = ProcessLock(args.config.resolve().parent/'state')
    try:
        asyncio.run(VPNHub(config, args.config.resolve().parent,
                           sources=sources, source_order=source_order).run())
    except KeyboardInterrupt:
        pass
    finally:
        lock.close()


if __name__ == '__main__':
    main()
