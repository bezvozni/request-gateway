"""A stub of the route provider, on loopback: its HTTP API, its stream and its proxy.

It answers as CONTRACT.md of github.com/bezvozni/route-provider says, where the same file
is checked against the real server (D-157). It checks nothing and opens no route: a test
lists the routes, moves them and takes them away.
"""
import asyncio
import base64
from contextlib import asynccontextmanager
import json

from aiohttp import web
from aiohttp.test_utils import TestServer


class StubRoutes:
    def __init__(self, exits):
        self.exits = dict(exits)        # route id -> exit IP
        self.ready = True
        self.given = 0
        self.asked = []                 # the body of each ``next``
        self.passed = []                # (route id, request line) of each proxied request
        self.watchers = []
        self.port = self.proxy_port = 0
        self.server = self.proxy_server = None

    @property
    def url(self):
        return f'http://127.0.0.1:{self.port}'

    def view(self, name):
        return {'id': name, 'service': 'stub', 'exit_ip': self.exits[name], 'latency_ms': 10, 'ends_at': None,
                'proxy_url': f'http://{name}@127.0.0.1:{self.proxy_port}'}

    def listing(self):
        return {'ready': self.ready, 'routes': [self.view(name) for name in self.exits]}

    # --- what a test does to the routes --------------------------------------------------
    def move(self, name, exit_ip):
        kind = 'changed' if name in self.exits else 'added'
        self.exits[name] = exit_ip
        self.tell(kind, {'route': self.view(name)})

    def remove(self, name):
        del self.exits[name]
        self.tell('removed', {'id': name})

    def tell(self, kind, data):
        for events in self.watchers:
            events.put_nowait((kind, data))

    async def up(self):
        """Start, or start again on the same ports."""
        app = web.Application()
        app.router.add_post('/v1/routes/next', self.next)
        app.router.add_get('/v1/routes', self.list)
        app.router.add_get('/v1/routes/watch', self.watch)
        app.router.add_get('/v1/routes/{id}', self.get)
        self.server = TestServer(app, port=self.port)
        await self.server.start_server()
        self.port = self.server.port
        self.proxy_server = await asyncio.start_server(self.proxy, '127.0.0.1', self.proxy_port)
        self.proxy_port = self.proxy_server.sockets[0].getsockname()[1]
        return self

    async def down(self):
        self.tell(None, None)
        self.proxy_server.close()
        await self.proxy_server.wait_closed()
        await self.server.close()

    # --- the API ------------------------------------------------------------------------
    async def next(self, request):
        body = await request.json()
        self.asked.append(body)
        free = [name for name, address in self.exits.items() if not {name, address, 'stub'} & set(body['exclude'])]
        if not free:
            return web.json_response({'error': 'no_healthy_provider'}, status=503, headers={'Retry-After': '5'})
        self.given += 1
        return web.json_response(self.view(free[(self.given - 1) % len(free)]))

    async def list(self, _request):
        return web.json_response(self.listing())

    async def get(self, request):
        name = request.match_info['id']
        if name not in self.exits:
            return web.json_response({'error': 'unknown_route'}, status=404)
        return web.json_response(self.view(name))

    async def watch(self, request):
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
        await response.prepare(request)
        events = asyncio.Queue()
        self.watchers.append(events)
        version, kind, data = 1, 'snapshot', self.listing()
        try:
            while kind is not None:
                body = json.dumps({'version': version, **data})
                await response.write(f'event: {kind}\ndata: {body}\n\n'.encode())
                version += 1
                kind, data = await events.get()
        finally:
            self.watchers.remove(events)
        return response

    # --- the proxy ----------------------------------------------------------------------
    async def proxy(self, reader, writer):
        """Answers for the site itself, with the exit IP the request would leave from."""
        try:
            head = (await reader.readuntil(b'\r\n\r\n')).decode('latin-1')
            lines = head.split('\r\n')
            token = next((line.split()[-1] for line in lines if line.lower().startswith('proxy-authorization:')), '')
            name = base64.b64decode(token).decode().partition(':')[0]
            if name not in self.exits:
                writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                             b'Proxy-Authenticate: Basic realm="VPN Hub"\r\nContent-Length: 0\r\n\r\n')
            else:
                self.passed.append((name, lines[0]))
                body = self.exits[name].encode()
                writer.write(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s'
                             % (len(body), body))
            await writer.drain()
        finally:
            writer.close()


@asynccontextmanager
async def stub_routes(exits):
    stub = await StubRoutes(exits).up()
    try:
        yield stub
    finally:
        await stub.down()
