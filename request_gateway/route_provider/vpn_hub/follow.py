"""A copy of the route provider's table that follows its stream.

A daemon thread reads ``VPNHubClient.watch()`` and keeps the view of every listed route.
While the stream is up, ``table()`` gives that copy, so a client sees that a route went
away or moved without asking the provider. When the stream is down, ``table()`` gives
None, and the client asks the provider itself (``routes()``, ``route(id)``).

``on_event(kind, data)``, if given, is called in the follower's thread after each event
is applied. The session manager and the solver's entry (``pinggy``) use this.
"""
import threading


class RouteFollower:
    def __init__(self, hub, on_event=None):
        self.hub, self.on_event = hub, on_event
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.live = False      # a snapshot came, and the connection has not ended since
        self.ready = False
        self.routes = {}       # route id -> route view
        self.thread = threading.Thread(target=self._run, name='route-follower', daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _run(self):
        try:
            for kind, data in self.hub.watch(stop=self.stop):
                self.apply(kind, data)
                if self.on_event is not None:
                    try:
                        self.on_event(kind, data)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            with self.lock:
                self.live = False

    def apply(self, kind, data):
        with self.lock:
            if kind == 'snapshot':
                self.routes = {route['id']: route for route in data['routes']}
                self.ready, self.live = data['ready'] is True, True
            elif kind in ('added', 'changed'):
                self.routes[data['route']['id']] = data['route']
            elif kind == 'removed':
                self.routes.pop(data['id'], None)
            elif kind == 'ready':
                self.ready = data['ready'] is True
            elif kind == 'lost':
                self.live = False

    def table(self):
        """``(ready, {route id: route view})`` while the stream is up, else None."""
        with self.lock:
            return (self.ready, dict(self.routes)) if self.live else None

    def close(self):
        self.stop.set()
