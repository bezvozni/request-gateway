"""The route provider's list as the session manager follows it.

Sessions: the session manager follows the provider's route stream and closes a
session whose route is gone or shows another exit IP at the next reap. While the
stream is down it reads the routes every ``ROUTES_SECONDS`` instead.

New routes: a new route is checked on every site before anyone gets it for that site
(D-142). ``first_checks_due`` names each route the provider lists for the first
time, once per site the route serves; the session manager then opens the site on
exactly that route (``SessionService.open_on``).

The stream starts on first use: by the first session or the first look for new routes.
"""
import asyncio
import time

from request_gateway.session_manager.route_choice import where

# How often the routes are read, while the route stream is down, to close
# sessions whose route is gone or changed.
ROUTES_SECONDS = 5
# A route not listed for this long is forgotten: listed again, it is new.
SEEN_SECONDS = 24 * 3600


class RouteWatch:
    def __init__(self, hub, *, wall_clock=time.time):
        self.hub, self.wall_clock = hub, wall_clock
        self.follower = None  # the route stream, once a session or a first check needs it
        self.routes_due = 0.0
        self.seen = {}        # (route id, exit IP) -> when last listed
        self.settled = False  # the provider said it was ready once: what it lists from then on is new

    def _follower(self):
        """The route stream, started on first use. A provider client without
        ``watch`` (an older one, a test's fake) has none and leaves the service on
        reading the list."""
        if self.follower is None and callable(getattr(self.hub, 'watch', None)):
            from request_gateway.route_provider.vpn_hub.follow import RouteFollower
            self.follower = RouteFollower(self.hub).start()
        return self.follower

    def _followed(self):
        """The routes as the stream last told them, or None while it is down."""
        follower = self._follower()
        table = None if follower is None else follower.table()
        if table is None:
            return None
        ready, routes = table
        return ready, {route_id: route['exit_ip'] for route_id, route in routes.items()}

    def first_checks_due(self, sites):
        """``(site, route)`` for each route listed for the first time, once per site it serves.

        Whether a route serves a site is the route provider's choice of sources (a Tor
        route serves Google only). New is a route id and exit IP never listed before:
        a route whose IP changed is new. What the provider lists until it first says it is
        ready is what it had before this service started (providers send their lists again
        after a start), so it is known, not new. While the stream is down nothing is
        due; what came meanwhile is, once it is back."""
        from request_gateway.route_provider.sources import serves
        follower = self._follower()
        table = None if follower is None else follower.table()
        if table is None:
            return []
        ready, routes = table
        now, due = self.wall_clock(), []
        for route in routes.values():
            listed = (route.get('id'), route.get('exit_ip'))
            if self.settled and listed not in self.seen:
                due.extend((site, route) for site in sites if serves(route, site.domains))
            self.seen[listed] = now
        self.settled = self.settled or ready
        for listed in [listed for listed, when in self.seen.items() if when + SEEN_SECONDS <= now]:
            del self.seen[listed]
        return due

    async def moved(self, sessions, now):
        """Ids of ``sessions`` (id -> session) whose route the provider no longer lists,
        or lists with another exit IP.

        From the route stream at every reap; while it is down, from the list read every
        ``ROUTES_SECONDS``. An unreadable list closes nothing; a route missing from a list
        that is not ready yet (the provider just started) closes nothing either."""
        if not sessions:
            return set()
        followed = self._followed()
        if followed is not None:
            ready, exits = followed
        else:
            if now < self.routes_due:
                return set()
            self.routes_due = now + ROUTES_SECONDS
            try:
                listing = await asyncio.to_thread(self.hub.routes)
                ready = listing['ready'] is True
                exits = {route['id']: route['exit_ip'] for route in listing['routes']}
            except Exception:
                return set()
        moved = set()
        for session_id, session in sessions.items():
            route_id, address = where(session.handle)
            if route_id in exits:
                if exits[route_id] != address:
                    moved.add(session_id)
            elif ready:
                moved.add(session_id)
        return moved

    def close(self):
        if self.follower is not None:
            self.follower.close()
