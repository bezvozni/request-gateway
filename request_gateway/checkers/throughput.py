"""What each site's traffic did on each route, from requests already sent.

The gateway sends no request just to measure: every number comes from a
client's fetch, a session's warm-up on the site's check page (with its CAPTCHA
solve, if one came) or a solve on a client's URL. A new route's first check
 is such a warm-up. Per site and route (Hub provider
id or Tor), since the gateway started:

- ``requests``: answers the gateway got for clients, split into ``ok`` (below
  400), ``client_errors`` (4xx but 429), ``rate_limited`` (429) and
  ``server_errors`` (5xx); ``failed``: no answer at all (network, timeout);
- ``seconds`` and ``bytes`` of those answers: average time and bytes per second;
- ``challenges`` and ``blocks``: protection pages among the reported answers,
  ``challenged_after_warmup``: a challenge on the first request after a warm-up;
- ``warmups``: sessions opened on the route; ``warmup_solves``: those whose
  check page needed a CAPTCHA that was solved (paid); ``warmup_failures``:
  opens that ended without a session after a route was given;
- ``solves`` and ``solve_failures``: CAPTCHAs on a client's URL.

Nothing here is site-specific; the numbers live in memory and start over when
the gateway restarts.
"""
import time

COUNTERS = ('requests', 'ok', 'client_errors', 'rate_limited', 'server_errors', 'failed',
            'challenges', 'blocks', 'challenged_after_warmup',
            'warmups', 'warmup_solves', 'warmup_failures', 'solves', 'solve_failures')
TOO_MANY_REQUESTS = 429


class Throughput:
    def __init__(self, wall_clock=time.time):
        self.wall_clock = wall_clock
        self.since = wall_clock()
        self.routes = {}           # (site, route) -> counters, seconds, bytes, exit_ip, last_at

    def _row(self, site, route, exit_ip):
        key = (site, route or 'unknown')
        row = self.routes.get(key)
        if row is None:
            row = self.routes[key] = dict.fromkeys(COUNTERS, 0)
            row.update(seconds=0.0, bytes=0, exit_ip=None, last_at=None)
        if exit_ip:
            row['exit_ip'] = exit_ip
        row['last_at'] = self.wall_clock()
        return row

    def answer(self, site, route, exit_ip, status, seconds, size):
        """An answer the site gave to a client's request: its status, time and size."""
        row = self._row(site, route, exit_ip)
        row['requests'] += 1
        if status == TOO_MANY_REQUESTS:
            row['rate_limited'] += 1
        elif status < 400:
            row['ok'] += 1
        elif status < 500:
            row['client_errors'] += 1
        else:
            row['server_errors'] += 1
        row['seconds'] += max(0.0, seconds)
        row['bytes'] += size

    def failure(self, site, route, exit_ip):
        """A client's request that got no answer through the route."""
        self._row(site, route, exit_ip)['failed'] += 1

    def verdict(self, site, route, exit_ip, state, reason):
        """The provider's verdict on a reported answer: a challenge or a block."""
        row = self._row(site, route, exit_ip)
        if state == 'challenge':
            row['challenges'] += 1
        elif state == 'blocked':
            row['blocks'] += 1
        if reason == 'challenged_right_after_vouch':
            row['challenged_after_warmup'] += 1

    def opened(self, site, route, exit_ip, solved):
        """A session opened on the route: one warm-up, with a paid solve if ``solved``."""
        row = self._row(site, route, exit_ip)
        row['warmups'] += 1
        row['warmup_solves'] += bool(solved)

    def open_failed(self, site, route, exit_ip):
        """A route was given but no session came of it (target rejected, solver failed)."""
        self._row(site, route, exit_ip)['warmup_failures'] += 1

    def solve(self, site, route, exit_ip, solved):
        """A CAPTCHA on a client's URL: solved or not."""
        self._row(site, route, exit_ip)['solves' if solved else 'solve_failures'] += 1

    def report(self):
        """Per site: totals and routes, busiest first."""
        sites = {}
        for (site, route), row in self.routes.items():
            entry = sites.setdefault(site, {'total': dict.fromkeys(COUNTERS, 0) | {'seconds': 0.0, 'bytes': 0},
                                            'routes': []})
            for name in (*COUNTERS, 'seconds', 'bytes'):
                entry['total'][name] += row[name]
            entry['routes'].append({'route': route, 'exit_ip': row['exit_ip'], 'last_at': row['last_at'],
                                    **{name: row[name] for name in COUNTERS}, **_rates(row)})
        for entry in sites.values():
            total = entry['total']
            total.update(_rates(total))
            del total['seconds']
            entry['routes'].sort(key=lambda r: (-r['requests'] - r['warmups'], r['route']))
        return {'since': self.since, 'sites': sites}


def _rates(row):
    answered = row['requests']
    return {'avg_ms': round(row['seconds'] / answered * 1000) if answered else None,
            'bytes_per_second': round(row['bytes'] / row['seconds']) if row['seconds'] > 0 else None,
            'bytes': row['bytes']}
