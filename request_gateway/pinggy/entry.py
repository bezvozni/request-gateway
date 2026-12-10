"""The CAPTCHA solver's way in from the internet: the Pinggy tunnel, grants, the entry.

The solver's browser runs at the CAPTCHA service, not on this host. To work on a session's
route it connects to this entry, which a Pinggy Pro ssh tunnel exposes on the internet.
The entry faces the internet, so it lets in only a grant: one solve's way into one route,
for the session's domains and a short time (``grants.py``). Without a grant, anyone who
found the address would ride our VPNs. An allowed connection goes on to the route's own
proxy at the route provider, with the route id as the user name (``proxy.py``). So the
route provider never learns about the solver, and any route can carry a solve, Tor's
included. Whether a site's solver may work on Tor is the site's rule.

``PinggyEntry`` is the service, built from those parts and the tunnel (``tunnel.py``).
It follows the route provider's stream: a route that goes away or moves ends its
grants, and while the stream is down the entry asks the provider about the route on each
new connection. It keeps the tunnel up, serves its API and runs them all (``run``).
``main`` runs it: ``python -m request_gateway.pinggy``.

This service runs in its own container. It outlives deploys of ``routes`` and
``gateway``: two gateways run side by side during a deploy, and one tunnel cannot
belong to both.
"""
import asyncio
import json
import os
from pathlib import Path
import time

from aiohttp import web

from request_gateway.pinggy.errors import EntryError
from request_gateway.pinggy.grants import Grants, requested
from request_gateway.pinggy.proxy import EntryProxy
from request_gateway.pinggy.tunnel import PinggyTunnel, external_health_view
from request_gateway.shared import jsonlog
from request_gateway.shared.aio import on_sigterm
from request_gateway.shared.http_json import error_response

# The entry listens on the container's loopback only: the tunnel forwards to it.
ENTRY_PORT = 18887
# Grants are asked for here, from the compose network only (the gateway's solver).
API_PORT = 18886


def _token(config):
    # Pinggy Pro token: no tunnel time limit, one persistent TCP port. Kept out of Git and logs.
    token = os.environ.get('PINGGY_TOKEN', '').strip()
    token_file = os.environ.get('PINGGY_TOKEN_FILE', '').strip()
    if not token and token_file:
        token = Path(token_file).read_text(encoding='utf-8').strip()
    return token or config.get('token')


class PinggyEntry(EntryProxy):
    def __init__(self, config=None, state=None, *, routes=None):
        """``routes``: the route provider's client (``VPNHubClient``; ``VPN_HUB_URL`` names
        its address). ``state``: the tunnel's files and the refused destinations' log."""
        config = dict(config or {})
        token = _token(config)
        if token:
            config['token'] = token
        self.config = config
        self.state = Path(state or os.environ.get('PINGGY_STATE_DIR') or Path(__file__).resolve().parent / 'state')
        self.state.mkdir(parents=True, exist_ok=True)
        self.entry_port = int(config.get('entry_port', ENTRY_PORT))
        self.api_port = int(os.environ.get('PINGGY_API_PORT') or config.get('api_port', API_PORT))
        self.bind_host = (os.environ.get('PINGGY_HOST') or config.get('bind_host') or '127.0.0.1').strip()
        if routes is None:
            from request_gateway.route_provider.vpn_hub.client import VPNHubClient
            routes = VPNHubClient()
        self.routes = routes
        self.grants = Grants(self.state / 'refused-destinations.jsonl')
        self.tunnel = None
        self.follower = None
        self.stop_event = asyncio.Event()
        self.external_lock = asyncio.Lock()
        self.tasks = []
        self.started_at = time.time()
        # Client payload bytes since start, by each grant's first domain.
        self.traffic = {}

    # --- routes -------------------------------------------------------------------------
    def follow_routes(self):
        """Follow the route provider's stream: a route gone or moved ends its grants."""
        if self.follower is not None or not callable(getattr(self.routes, 'watch', None)):
            return
        from request_gateway.route_provider.vpn_hub.follow import RouteFollower
        loop = asyncio.get_running_loop()

        def on_event(kind, data):
            loop.call_soon_threadsafe(self.route_event, kind, data)
        self.follower = RouteFollower(self.routes, on_event=on_event).start()

    def route_event(self, kind, data):
        if kind == 'snapshot':
            # The stream (re)connected: end what went away or moved while it was down.
            self.grants.listed({route['id']: route.get('exit_ip') for route in data['routes']})
        elif kind == 'removed':
            self.grants.route_moved(data['id'], None)
        elif kind == 'changed':
            self.grants.route_moved(data['route']['id'], data['route'].get('exit_ip'))

    async def route(self, route_id):
        """The route's view while it is listed, else None: from the stream, or the provider."""
        table = None if self.follower is None else self.follower.table()
        if table is not None:
            return table[1].get(route_id)
        return await asyncio.to_thread(self.routes.route, route_id)

    # --- grants -------------------------------------------------------------------------
    async def grant(self, payload):
        """Let the solver's browser use one listed route through the entry, for one solve."""
        route_id, domains, seconds = requested(payload)
        self.grants.prune()
        tunnel = self.tunnel
        if not tunnel or not tunnel.ready():
            raise EntryError('external_bridge_unavailable')
        try:
            route = await self.route(route_id)
        except Exception:
            raise EntryError('routes_unavailable') from None
        if route is None:
            raise EntryError('unknown_route', 404)
        return self.grants.issue(route, domains, seconds, (tunnel.host, tunnel.port)).view()

    # --- the tunnel ---------------------------------------------------------------------
    async def restart_external(self):
        if self.external_lock.locked():
            raise EntryError('external_restart_in_progress', 409)
        async with self.external_lock:
            self.grants.prune()
            if self.tunnel:
                await asyncio.to_thread(self.tunnel.stop)
            self.tunnel = PinggyTunnel(self.state / 'pinggy', self.entry_port, self.config)
            await asyncio.to_thread(self.tunnel.start)
            # A grant carries its address in its URL: a new address ends it. Pinggy Pro keeps
            # its TCP port, so grants outlive a reconnect.
            self.grants.tunnel_moved((self.tunnel.host, self.tunnel.port))
            await self.tunnel.refresh_health()

    async def external_loop(self):
        retry_at = 0
        while not self.stop_event.is_set():
            if not self.tunnel or not self.tunnel.alive():
                if time.time() >= retry_at:
                    try:
                        await self.restart_external()
                    except Exception as exc:
                        (self.state / 'external_error.json').write_text(json.dumps({
                            'at': time.time(), 'error': type(exc).__name__}), encoding='utf-8')
                    retry_at = time.time() + 60
            else:
                await self.tunnel.refresh_health()
            try:
                await asyncio.wait_for(self.stop_event.wait(), 5)
            except asyncio.TimeoutError:
                pass

    def status(self):
        self.grants.prune()
        return {'grants': len(self.grants), 'entry_port': self.entry_port, 'api_port': self.api_port,
                'external_ready': bool(self.tunnel and self.tunnel.ready()),
                'external_health': external_health_view(self.tunnel),
                'routes_followed': bool(self.follower is not None and self.follower.table() is not None),
                'started_at': self.started_at, 'traffic': self.traffic}

    # --- API ----------------------------------------------------------------------------
    async def api(self, request):
        path, method = request.path, request.method
        try:
            if path == '/v1/status' and method == 'GET':
                return web.json_response(self.status())
            if path == '/v1/grants' and method == 'POST':
                return web.json_response(await self.grant(await request.json()), status=201)
            if path.startswith('/v1/grants/') and method == 'DELETE':
                return web.json_response({'revoked': self.grants.revoke(path.rsplit('/', 1)[1])})
            if path == '/v1/external/restart' and method == 'POST':
                if not self.config.get('token'):
                    raise EntryError('pinggy_token_missing', 400)
                await self.restart_external()
                return web.json_response({'external_ready': self.tunnel.ready()})
            return web.json_response({'error': 'not_found'}, status=404)
        except EntryError as exc:
            return error_response(exc.code, exc.status)
        except (ValueError, TypeError, KeyError):
            return web.json_response({'error': 'invalid_request'}, status=400)

    async def run(self):
        on_sigterm(self.stop_event.set)
        # Only the tunnel, on this host, connects here: grants only.
        entry = await asyncio.start_server(self.entry, '127.0.0.1', self.entry_port)
        runner = web.AppRunner(web.Application(client_max_size=16384), access_log=None)
        runner.app.router.add_route('*', '/{path:.*}', self.api)
        try:
            await runner.setup()
            await web.TCPSite(runner, self.bind_host, self.api_port).start()
            self.follow_routes()
            if self.config.get('token'):
                self.tasks.append(asyncio.create_task(self.external_loop()))
            else:
                # No anonymous Pinggy Free fallback: the entry stays closed.
                jsonlog.event('pinggy', 'external_unavailable', reason='pinggy_token_missing')
            jsonlog.event('pinggy', 'listening', api_port=self.api_port, entry_port=self.entry_port)
            while not self.stop_event.is_set():
                self.grants.prune()
                try:
                    await asyncio.wait_for(self.stop_event.wait(), 1)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.stop_event.set()
            if self.follower is not None:
                self.follower.close()
            entry.close()
            self.grants.revoke_all()
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            await entry.wait_closed()
            await runner.cleanup()
            if self.tunnel:
                await asyncio.to_thread(self.tunnel.stop)


def main():
    config = {}
    path = os.environ.get('PINGGY_CONFIG', '').strip()
    if path:
        config = json.loads(Path(path).read_text(encoding='utf-8'))
    try:
        asyncio.run(PinggyEntry(config).run())
    except KeyboardInterrupt:
        pass
