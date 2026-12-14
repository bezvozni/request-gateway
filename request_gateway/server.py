"""Local HTTP API of the session service and request gateway on 127.0.0.1:18890.

    GET    /v1/fetch?url=...&key=... the page: {"status", "url", "text" | "content_base64", ...}
    POST   /v1/fetch                 {"url": ..., "key": ..., "headers": {"Range": ...}} the same, with request headers
    POST   /v1/sessions              {"site": "fiverr", "domains": []}
    POST   /v1/sessions/heartbeat    {"session_ids": [...]} -> {"alive": [...], "ended": [...]}
    POST   /v1/sessions/{id}/check   {"url": ..., "status": 403, "headers": {...}, "body": "..."}
    DELETE /v1/sessions/{id}
    GET    /v1/sessions              sessions without proxy URLs or cookies
    GET    /v1/solvers               per site: CAPTCHA service order, current, set aside
    GET    /v1/pacing                per site: request spacing, refusal rests and the IPs resting now
    GET    /v1/throughput            per site and route: what real requests, warm-ups and solves did;
                                     ``first_checks``: new routes' checks pending and how they ended
    GET    /v1/health                {"ok", "sessions", "version", "draining"}
    POST   /v1/shutdown              stop taking requests, finish the current ones, close sessions, exit

Only a holder can say it is alive. A client renews its sessions every 10 s
by /v1/sessions/heartbeat (a check counts too); a session not renewed for 15 s
(``heartbeat_seconds`` in its answer) ends. Nothing else ends it on a clock: it
has no TTL; ``expires_at`` is null unless its route has an end of its own
(a Tor circuit). A /v1/fetch ``key`` lives while
requests come with it, and a pool session while requests use it: after 15 s
without one the key is let go and the session closed. A route new to the route
provider gets a first check on every site it serves before the site's sessions get
it: a pool session opened on it, which a waiting request may take. When
nothing can serve a
request now, the answer is ``503`` at once, with ``retry_after`` when known.

``version`` comes from REQUEST_GATEWAY_VERSION ("dev" when unset): a release
restarts the service with /v1/shutdown and then checks the new version.

In Docker the edge (Caddy) holds the port and forwards to every gateway
container. A draining gateway marks with ``X-Gateway-Draining: 1`` the answers
it gave without doing any work: the refusal ``503 shutting_down`` and the control
reads (health, solvers, pacing, throughput). The edge sends such a request to
another gateway; an answer to work begun before the drain is never marked.

Loopback only and without authentication, like the Hub API: a session's answer
carries its route's proxy URL and cookies, so this port must never be exposed.
Request bodies, proxy URLs and cookies are never logged.

Telemetry (D-156): under ``opentelemetry-instrument`` each API request is a SERVER span
named by its route. Its URL would name a session id, which lets anyone use the session,
and a fetch's URL and key: ``url.path`` keeps the route's template and ``url.query``
only the names of the parameters. The loop refreshes the gauges every second.

    python -X utf8 -B -m request_gateway.server

REQUEST_GATEWAY_PORT picks another port (default 18890), for example a development
instance next to the stable one; REQUEST_GATEWAY_HOST picks the interface.
"""
import asyncio
import ipaddress
import json
import os

from aiohttp import web
from opentelemetry import trace

from request_gateway.gateway import FetchFailed, Gateway
from request_gateway.pinggy.client import PinggyClient
from request_gateway.session_manager.service import SessionService, SessionUnavailable
from request_gateway.shared import jsonlog
from request_gateway.shared.aio import on_sigterm
from request_gateway.shared.env import tcp_port

HOST, PORT = '127.0.0.1', 18890
# A container listens on all its interfaces (REQUEST_GATEWAY_HOST=0.0.0.0); compose
# publishes the port on the host's loopback only. The API has no authentication
# and session answers carry proxy URLs: never publish it on 0.0.0.0 of a host.
BODY_LIMIT = 4 * 1024 * 1024
# How often sessions whose holder is gone are closed; routes are read every 5 s.
REAP_SECONDS = 1
# Not counted as work in progress: they never touch a session.
_CONTROL = ('/v1/health', '/v1/shutdown', '/v1/solvers', '/v1/pacing', '/v1/throughput')
# Set by a draining gateway on an answer that did no work: the edge retries it elsewhere.
DRAINING_HEADER = 'X-Gateway-Draining'


def _loopback(request):
    try:
        return ipaddress.ip_address(request.remote or '').is_loopback
    except ValueError:
        return False


@web.middleware
async def _private_url(request, handler):
    """Keep the SERVER span's URL to its template and parameter names (see the module)."""
    span = trace.get_current_span()
    if span.is_recording():
        resource = getattr(request.match_info.route, 'resource', None)
        span.set_attribute('url.path', getattr(resource, 'canonical', None) or '')
        if request.query_string:
            span.set_attribute('url.query', '&'.join(f'{name}=REDACTED' for name in dict.fromkeys(request.query)))
    return await handler(request)


def _error(status, code, **extra):
    return web.json_response({'error': code, **extra}, status=status)


async def _json(request):
    try:
        value = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text=json.dumps({'error': 'invalid_json', 'retryable': False, 'outcome': 'failed'}),
                                 content_type='application/json')
    if not isinstance(value, dict):
        raise web.HTTPBadRequest(text=json.dumps({'error': 'invalid_request', 'retryable': False, 'outcome': 'failed'}),
                                 content_type='application/json')
    return value


def build_app(service, gateway=None, *, stop=None):
    """``stop`` is set by /v1/shutdown once no request is left in progress."""
    routes = web.RouteTableDef()
    stop = stop or asyncio.Event()
    state = {'draining': False, 'inflight': 0}
    idle = asyncio.Condition()

    @web.middleware
    async def drain(request, handler):
        if request.path in _CONTROL:
            response = await handler(request)
            if state['draining'] and request.method == 'GET':
                response.headers[DRAINING_HEADER] = '1'
            return response
        if state['draining']:
            response = _error(503, 'shutting_down', retryable=True, outcome='unavailable')
            response.headers[DRAINING_HEADER] = '1'
            return response
        state['inflight'] += 1
        try:
            return await handler(request)
        finally:
            state['inflight'] -= 1
            async with idle:
                idle.notify_all()

    async def _finish():
        async with idle:
            await idle.wait_for(lambda: state['inflight'] == 0)
        stop.set()

    def begin_drain():
        """One way to stop for /v1/shutdown and SIGTERM (docker stop): refuse new work, finish the rest."""
        if not state['draining']:
            state['draining'] = True
            if gateway is not None:
                gateway.draining = True    # no new route's first check from here on
            state['finish'] = asyncio.create_task(_finish())  # keep a reference

    if gateway is not None:
        async def _fetch(url, key, headers=None):
            if not url or not isinstance(url, str) or (
                    key is not None and not (isinstance(key, str) and 0 < len(key) <= 200)):
                return _error(400, 'invalid_request', retryable=False, outcome='failed')
            try:
                return web.json_response(await gateway.fetch(url, key=key, headers=headers))
            except FetchFailed as error:
                extra = {name: value for name, value in (('reason', error.reason),
                         ('retry_after', error.retry_after)) if value is not None}
                return _error(error.status, error.code, retryable=error.retryable,
                              outcome=error.outcome, **extra)

        @routes.get('/v1/fetch')
        async def fetch(request):
            return await _fetch(request.query.get('url'), request.query.get('key') or None)

        @routes.post('/v1/fetch')
        async def fetch_with_headers(request):
            # The client's POST carries headers; the site still gets a GET.
            payload = await _json(request)
            return await _fetch(payload.get('url'), payload.get('key') or None, payload.get('headers'))

        @routes.get('/v1/pacing')
        async def pacing(request):
            return web.json_response({'sites': gateway.pacing()})

    @routes.get('/v1/health')
    async def health(request):
        return web.json_response({'ok': not state['draining'], 'sessions': len(service.sessions),
                                  'version': os.environ.get('REQUEST_GATEWAY_VERSION') or 'dev',
                                  'draining': state['draining']})

    @routes.post('/v1/shutdown')
    async def shutdown(request):
        # In a container the caller is Docker's bridge, not loopback: stopping
        # there is `docker stop` (SIGTERM), the same drain without this endpoint.
        if not _loopback(request):
            return _error(403, 'loopback_only')
        begin_drain()
        return web.json_response({'draining': True, 'inflight': state['inflight']}, status=202)

    @routes.get('/v1/sessions')
    async def listing(request):
        return web.json_response({'sessions': service.list()})

    @routes.get('/v1/solvers')
    async def solvers(request):
        return web.json_response({'sites': service.solvers()})

    @routes.get('/v1/throughput')
    async def throughput(request):
        report = service.throughput.report()
        if gateway is not None:
            report['first_checks'] = gateway.first_check_report()
        return web.json_response(report)

    @routes.post('/v1/sessions')
    async def create(request):
        payload = await _json(request)
        try:
            # The client holds it: it lives while the client renews it, with no TTL.
            session = await service.create(payload.get('site'), domains=payload.get('domains') or (),
                                           renewed=True)
        except ValueError as error:
            return _error(400, str(error))
        except SessionUnavailable as error:
            return _error(503, error.code, retryable=error.retryable)
        return web.json_response(session, status=201)

    @routes.post('/v1/sessions/heartbeat')
    async def heartbeat(request):
        payload = await _json(request)
        ids = payload.get('session_ids')
        if not isinstance(ids, list) or len(ids) > 1000 or any(
                not isinstance(value, str) or not 0 < len(value) <= 64 for value in ids):
            return _error(400, 'invalid_session_ids', retryable=False, outcome='failed')
        return web.json_response(service.heartbeat(ids))

    @routes.post('/v1/sessions/{session_id}/check')
    async def check(request):
        payload = await _json(request)
        body = payload.get('body') or ''
        headers = payload.get('headers') or {}
        if not isinstance(body, str) or not isinstance(headers, dict):
            return _error(400, 'invalid_request')
        try:
            result = await service.check(request.match_info['session_id'], url=payload.get('url'),
                                         status=payload.get('status'),
                                         headers={str(k): str(v) for k, v in headers.items()}, body=body)
        except KeyError:
            return _error(404, 'unknown_session')
        except ValueError as error:
            return _error(400, str(error))
        return web.json_response(result)

    @routes.delete('/v1/sessions/{session_id}')
    async def close(request):
        return web.json_response({'closed': await service.close(request.match_info['session_id'])})

    app = web.Application(client_max_size=BODY_LIMIT, middlewares=[_private_url, drain])
    app.add_routes(routes)
    app['stop'] = stop
    app['drain'] = begin_drain
    return app


async def _reaper(service, stop, gateway=None):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), REAP_SECONDS)
        except asyncio.TimeoutError:
            await service.reap()
            if gateway is not None:
                await gateway.release_idle()
                gateway.check_new_routes()
                gateway.telemetry.refresh(gateway)
            service.telemetry.refresh(service)


def listen_port(port=None):
    """The port to listen on: the argument, else REQUEST_GATEWAY_PORT, else 18890."""
    if port is not None:
        return port
    value = os.environ.get('REQUEST_GATEWAY_PORT', '').strip()
    if not value:
        return PORT
    number = tcp_port(value)
    if number is None:
        raise ValueError(f'REQUEST_GATEWAY_PORT must be a port number 1-65535, got {value!r}')
    return number


async def serve(service=None, host=None, port=None):
    host = host or os.environ.get('REQUEST_GATEWAY_HOST') or HOST
    port = listen_port(port)
    # The solver's grants come from the pinggy service: the gateway gives its client.
    service = service or SessionService(grants=PinggyClient())
    stop = asyncio.Event()
    gateway = Gateway(service)
    app = build_app(service, gateway, stop=stop)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    on_sigterm(app['drain'])
    await web.TCPSite(runner, host, port).start()
    jsonlog.event('sessions', 'listening', port=port)
    try:
        await _reaper(service, stop, gateway)
    finally:
        await service.close_all()
        await runner.cleanup()


def main():
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
