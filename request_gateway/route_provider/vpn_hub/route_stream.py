"""The route table as a stream: a snapshot, then its changes, over Server-Sent Events.

``GET /v1/routes/watch`` answers ``text/event-stream``:

- ``snapshot``: ``{"version", "ready", "routes"}``, the table as ``GET /v1/routes`` gives it;
- ``added`` and ``changed``: ``{"version", "route"}``, one route each (a new exit IP, ping
  or end is a change);
- ``removed``: ``{"version", "id"}``;
- ``ready``: ``{"version", "ready"}`` when the provider's ``ready`` flag turns.

Every event carries the next version. A comment line goes out every
``HEARTBEAT_SECONDS`` so that both ends notice a dead connection. Nothing is replayed:
a client that connects again gets a fresh snapshot. A client that falls
``QUEUE_LIMIT`` events behind is dropped and does the same.

The stream compares the table with what it sent last, rather than hooking every place
that changes a route. So it never disagrees with ``GET /v1/routes``. It does so every
``TICK_SECONDS``, and at once when the Hub pokes it (a route changed).
"""
import asyncio
import collections
import json

from aiohttp import web

from request_gateway.shared import jsonlog

HEARTBEAT_SECONDS = 15
QUEUE_LIMIT = 1000
TICK_SECONDS = 1.0


def frame(kind, data):
    """One Server-Sent Event: its name and a one-line JSON body."""
    body = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    return f'event: {kind}\ndata: {body}\n\n'.encode()


class StreamClosed(Exception):
    """The stream ended for this client: the Hub stops, or the client fell behind."""


class Watcher:
    """One connected client: the events it has not been sent yet."""

    def __init__(self, snapshot, limit):
        self.snapshot, self.limit = snapshot, limit
        self.pending = collections.deque()
        self.wake = asyncio.Event()
        self.ended = None   # None while it may receive; else why it ended

    def push(self, payload):
        if self.ended is not None:
            return
        if len(self.pending) >= self.limit:
            self.end('behind')
            return
        self.pending.append(payload)
        self.wake.set()

    def end(self, reason):
        if self.ended is None:
            self.ended = reason
            self.pending.clear()
        self.wake.set()

    async def next(self, timeout):
        """The next event frame; None when nothing came for ``timeout`` seconds."""
        if not self.pending and self.ended is None:
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout)
            except asyncio.TimeoutError:
                return None
        if self.ended is not None:
            raise StreamClosed(self.ended)
        return self.pending.popleft() if self.pending else None


class RouteStream:
    """What clients following the table were sent, and the clients themselves."""

    def __init__(self, table, *, queue_limit=QUEUE_LIMIT):
        self.table = table   # () -> {"ready": bool, "routes": [route view, ...]}
        self.queue_limit = queue_limit
        self.version = 0
        self.ready = None
        self.routes = {}     # id -> route view, in the table's order (lowest ping first)
        self.watchers = set()
        self.closed = False
        self.wake = asyncio.Event()

    def poke(self):
        """Compare the table soon, not at the next tick."""
        self.wake.set()

    def refresh(self):
        """Compare the table with what was sent; send the differences. Returns them."""
        listing = self.table()
        fresh = {route['id']: route for route in listing['routes']}
        events = [('removed', {'id': route_id}) for route_id in self.routes if route_id not in fresh]
        for route_id, route in fresh.items():
            old = self.routes.get(route_id)
            if old is None:
                events.append(('added', {'route': route}))
            elif old != route:
                events.append(('changed', {'route': route}))
        ready = listing['ready'] is True
        if self.ready is not None and ready != self.ready:
            events.append(('ready', {'ready': ready}))
        self.ready, self.routes = ready, fresh
        for kind, data in events:
            self.version += 1
            payload = frame(kind, {'version': self.version, **data})
            for watcher in tuple(self.watchers):
                watcher.push(payload)
        return events

    def subscribe(self):
        """A new client: the table now (its snapshot), then whatever changes after it."""
        if self.closed:
            raise StreamClosed('stopping')
        self.refresh()
        snapshot = {'version': self.version, 'ready': self.ready, 'routes': list(self.routes.values())}
        watcher = Watcher(snapshot, self.queue_limit)
        self.watchers.add(watcher)
        return watcher

    def unsubscribe(self, watcher):
        self.watchers.discard(watcher)

    def close(self):
        """The Hub stops: every stream ends, so the API server does not wait for them."""
        self.closed = True
        for watcher in tuple(self.watchers):
            watcher.end('stopping')
        self.watchers.clear()

    async def run(self, stop, tick=TICK_SECONDS):
        """Compare the table every ``tick`` and whenever poked, until ``stop`` is set."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(self.wake.wait(), tick)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            try:
                self.refresh()
            except Exception as exc:
                # A broken comparison must not end the stream for everyone; the next
                # tick tries again from the same state.
                jsonlog.event('hub', 'route_stream_failed', error=type(exc).__name__, detail=str(exc)[:200])

    async def serve(self, request, heartbeat=HEARTBEAT_SECONDS):
        """``GET /v1/routes/watch``: the snapshot, then changes until either end leaves."""
        try:
            watcher = self.subscribe()
        except StreamClosed:
            return web.json_response({'error': 'stopping'}, status=503, headers={'Retry-After': '5'})
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream',
                                               'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
        try:
            await response.prepare(request)
            await response.write(frame('snapshot', watcher.snapshot))
            while True:
                try:
                    payload = await watcher.next(heartbeat)
                except StreamClosed:
                    break
                await response.write(b': keep-alive\n\n' if payload is None else payload)
        except (ConnectionError, RuntimeError):
            # The client left: a write to its closed transport fails.
            pass
        finally:
            self.unsubscribe(watcher)
        return response
