"""How long each service's routes live, as the route table showed it.

A route's life runs from the first table that lists it to the first that does not, or
that lists it with another exit IP: then a client that follows the table has
lost it. The Hub's stream compares the table every second, and ``observe`` rides on
that comparison. The last ``SAMPLES`` lives of each service are kept in memory.

``median`` is the service's typical life once it has ``MIN_SAMPLES`` lives, else None:
one early loss says little. A route listed before the Hub (re)started counts from
the first table after the start, so a life is never longer than it really was.
"""
import collections
import statistics
import time

SAMPLES = 20
MIN_SAMPLES = 3


class Lifetimes:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.listed = {}   # route id -> (service, exit IP, listed since)
        self.lives = {}    # service -> its last lives in seconds, oldest first

    def observe(self, routes):
        """``routes``: the route views of the table now (``GET /v1/routes``)."""
        now = self.clock()
        current = {route['id']: route for route in routes}
        for route_id, (service, address, since) in list(self.listed.items()):
            route = current.get(route_id)
            if route is None or route.get('exit_ip') != address:
                del self.listed[route_id]
                self.lives.setdefault(service, collections.deque(maxlen=SAMPLES)).append(now - since)
        for route_id, route in current.items():
            if route_id not in self.listed:
                self.listed[route_id] = (route.get('service'), route.get('exit_ip'), now)

    def median(self, service):
        lives = self.lives.get(service)
        if not lives or len(lives) < MIN_SAMPLES:
            return None
        return statistics.median(lives)

    def report(self):
        """Per service: the median life in seconds (None until ``MIN_SAMPLES``) and how
        many lives it rests on. No route ids or addresses."""
        return {service: {'median_seconds': None if (median := self.median(service)) is None else round(median),
                          'samples': len(lives)}
                for service, lives in sorted(self.lives.items())}
