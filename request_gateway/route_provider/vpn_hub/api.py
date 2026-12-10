"""The route provider's HTTP API.

``GET /v1/status``, ``PUT /v1/providers/<name>/routes`` (a provider's whole list),
``GET /v1/routes``, ``POST /v1/routes/next``, ``GET /v1/routes/watch`` (the stream),
``GET /v1/routes/<id>``, ``POST /v1/checks`` (a manual check job) and ``POST
/v1/shutdown``. An error is ``{"error": code}``; a 503 also says ``Retry-After: 5``.

The listener repairs itself: every 5 s ``api_listener_loop`` starts a new one if the
old one stopped accepting, without touching proxy connections.
"""
import asyncio
import json
import secrets
import socket
import time

from aiohttp import web

from request_gateway.route_provider.vpn_hub.routes import VPNHubError
from request_gateway.shared.http_json import error_response

# The API's paths, the most specific first. ``api`` serves them all; naming them gives
# the telemetry's spans and request metrics their endpoint (D-156). Any other path
# goes to ``api`` too, which answers 404.
PATHS = ('/v1/status', '/v1/providers/{name}/routes', '/v1/routes', '/v1/routes/next', '/v1/routes/watch',
         '/v1/routes/{id}', '/v1/checks', '/v1/shutdown')


class API:
    """The HTTP API of ``VPNHub``: ``run`` serves ``api_app``."""

    def status(self):
        self.prune()
        pools = {}
        for provider in self.providers.values():
            name = provider.config.get('pool')
            if name:
                pool = pools.setdefault(name, {'configured': 0, 'healthy': 0})
                pool['configured'] += 1
                pool['healthy'] += int(provider.healthy)
        return {'pushed': {name: {'routes': len(heard['ids']), 'heard_at': heard['heard_at']}
                           for name, heard in sorted(self.pushed.items())},
            'pools': pools,
            'proxy_port': self.config.get('proxy_port', 18888), 'api_port': self.config.get('api_port', 18889),
            'started_at': self.started_at, 'lifetimes': self.lifetimes.report(), 'traffic': self.traffic,
            'check_jobs': list(self.check_jobs.values())[-10:], 'catalog': self.catalog,
            'providers': [{'id': p.id, 'service': p.service, 'pool': p.config.get('pool'),
                'auto_select': p.config.get('auto_select', True), 'healthy': p.healthy,
                'exit_ip': p.exit_ip, 'detail': p.error, 'generation': p.generation,
                'checked_at': p.checked_at, 'latency_ms': p.latency_ms, 'speed': p.speed,
                'active_connections': p.connections,
                'next_check_at': p.next_check_at,
                'checking': bool(p.checks),
                'check_stage': ' / '.join(dict.fromkeys(c['stage'] for c in p.checks.values())),
                'check_started_at': min((c['started_at'] for c in p.checks.values()), default=None),
                'listed': self.route(p.id) is p} for p in self.providers.values()]}

    async def api(self, request):
        path, method = request.path, request.method
        try:
            if path == '/v1/status' and method == 'GET':
                return web.json_response(self.status())
            if path.startswith('/v1/providers/') and path.endswith('/routes') and method == 'PUT':
                # A provider sends its whole current list.
                payload = await request.json()
                if not isinstance(payload, dict) or set(payload) != {'routes'}:
                    raise VPNHubError('invalid_request', 400)
                name = path[len('/v1/providers/'):-len('/routes')]
                result = self.apply_pushed_routes(name, payload['routes'])
                return web.json_response({'provider': name, 'routes': len(self.pushed[name]['ids']), **result})
            if path == '/v1/routes' and method == 'GET':
                return web.json_response(self.routes())
            if path == '/v1/routes/next' and method == 'POST':
                return web.json_response(await self.next_route(await request.json()))
            if path == '/v1/routes/watch' and method == 'GET':
                return await self.route_stream.serve(request)
            if path.startswith('/v1/routes/') and method == 'GET':
                self.prune()
                provider = self.route(path.rsplit('/', 1)[1])
                if provider is None:
                    raise VPNHubError('unknown_route', 404)
                return web.json_response(self.route_view(provider))
            if path == '/v1/checks' and method == 'POST':
                payload = await request.json()
                if any(not job['finished'] for job in self.check_jobs.values()):
                    raise VPNHubError('check_already_running', 409)
                requested = payload.get('provider', 'all')
                providers = [p for p in self.providers.values() if p.config.get('enabled', True)
                    and (requested == 'all' or requested in (p.id, p.service))]
                if not providers:
                    raise VPNHubError('unknown_provider', 404)
                size = int(payload.get('download_bytes', 2097152))
                upload = int(payload.get('upload_bytes', 262144))
                if not 65536 <= size <= 8388608 or not 0 <= upload <= 1048576:
                    raise VPNHubError('invalid_bandwidth_sample_size', 400)
                if payload.get('pages'):
                    # Page checks are not the route provider's (D-155).
                    raise VPNHubError('page_checks_not_here', 400)
                job = {'id': secrets.token_hex(8), 'started_at': time.time(), 'done': 0,
                    'total': len(providers), 'bandwidth': bool(payload.get('bandwidth', False)),
                    'finished': False, 'error': None, 'current': None}
                self.check_jobs[job['id']] = job
                self.tasks.append(asyncio.create_task(
                    self.check_selected(job, providers, job['bandwidth'], size, upload)))
                return web.json_response(job, status=202)
            if path == '/v1/shutdown' and method == 'POST':
                self.stop_event.set()
                return web.json_response({'stopping': True})
            return web.json_response({'error': 'not_found'}, status=404)
        except VPNHubError as exc:
            return error_response(exc.code, exc.status)
        except (ValueError, TypeError, KeyError):
            return web.json_response({'error': 'invalid_request'}, status=400)

    def api_app(self):
        # A provider's whole list of routes fits: a thousand routes are about 150 KiB.
        app = web.Application(client_max_size=1 << 20)
        for path in PATHS:
            app.router.add_route('*', path, self.api)
        app.router.add_route('*', '/{path:.*}', self.api)
        return app

    async def ensure_api_listener(self):
        """Repair a stopped accept loop without touching proxy connections."""
        if self.stop_event.is_set():
            return False
        try:
            listening = bool(self.api_server is not None and self.api_server.is_serving() and
                self.api_server.sockets and all(sock.fileno() >= 0 and
                    sock.getsockopt(socket.SOL_SOCKET,socket.SO_ACCEPTCONN)
                    for sock in self.api_server.sockets))
        except OSError:
            listening = False
        if listening:
            return False
        if self.api_server is not None:
            self.api_server.close()
        self.api_server = await asyncio.get_running_loop().create_server(
            self.api_runner.server, self.bind_host, self.config.get('api_port',18889))
        return True

    async def api_listener_loop(self):
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(),5)
            except asyncio.TimeoutError:
                try:
                    await self.ensure_api_listener()
                except OSError as exc:
                    (self.state/'api-listener-error.json').write_text(json.dumps({
                        'at':time.time(),'error':type(exc).__name__,'errno':exc.errno}), encoding='utf-8')
