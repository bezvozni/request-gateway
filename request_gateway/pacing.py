"""The gateway's pacing: when a request to a site may go (``Site.pacing``).

The gateway paces each site the way its collectors used to: a minimum time between
requests on one exit IP and to the site, and a rest for an IP on a host after a
``429 Too Many Requests`` (doubling up to a cap) or a ``Retry-After``. Any other
status is the site's answer and goes to the client; the gateway knows a site's
throughput and its protection, not what it serves. The gateway's own requests
count in the spacing too: a session's warm-up on the site's check page and a
CAPTCHA solve on a client's URL.

``Pacer`` only keeps these times. The pool (``pool.py``) and the gateway wait for
them, and the gateway keeps a long-resting route out of the site's new sessions.
"""
import math

TOO_MANY_REQUESTS = 429


class Pacer:
    """Spacing and rests by site name; 'ip' is the session's exit IP (its route id when unknown)."""

    def __init__(self, wall_clock):
        self.wall_clock = wall_clock
        self.rest = {}             # (site, ip, host) -> until: refusals and Retry-After
        self.refusals = {}         # (site, ip, host) -> refusing answers in a row
        self.ip_next = {}          # (site, ip) -> earliest next request on this IP
        self.site_next = {}        # site -> earliest next request to the site

    @staticmethod
    def ip(session):
        return session.handle.route.get('exit_ip') or session.route_id or session.id

    def ready_at(self, site, session, host):
        """When the session's IP may send to ``host`` again: its spacing and any rest."""
        ip = self.ip(session)
        return max(self.ip_next.get((site.name, ip), 0), self.rest.get((site.name, ip, host), 0))

    def slot_at(self, site, ip, host):
        """When a request from ``ip`` to ``host`` may go: the site's spacing as well as the IP's."""
        return max(self.site_next.get(site.name, 0), self.ip_next.get((site.name, ip), 0),
                   self.rest.get((site.name, ip, host), 0))

    @staticmethod
    def window(site):
        """Rests this short are ordinary spacing: wait for the session instead of opening one."""
        return site.pacing.per_ip_seconds + site.pacing.site_seconds + 1

    def spend(self, site, session):
        """A request to the site went out from this session's IP: take the next slots from now.

        The gateway's own requests count too: a session's warm-up on the
        site's check page and a CAPTCHA solve on a client's URL.
        """
        self.spend_ip(site, self.ip(session))

    def spend_ip(self, site, ip):
        now = self.wall_clock()
        self.site_next[site.name] = max(self.site_next.get(site.name, 0), now + site.pacing.site_seconds)
        key = (site.name, ip)
        self.ip_next[key] = max(self.ip_next.get(key, 0), now + site.pacing.per_ip_seconds)

    def rest_left(self, site, host):
        """Seconds until the first of the site's IPs resting for ``host`` may send again, or None."""
        now = self.wall_clock()
        ends = [until for (name, _, rested), until in self.rest.items()
                if name == site.name and rested == host and until > now]
        return math.ceil(min(ends) - now) if ends else None

    def after(self, site, session, host, status, asked, now):
        """Rest the IP for this host after a 429 or a Retry-After; an answer below 400 resets the count.

        ``asked``: the seconds the answer's ``Retry-After`` asked for, read at ``now``.
        Returns when the rest ends if it is longer than ordinary spacing, else None.
        """
        pacing = site.pacing
        key = (site.name, self.ip(session), host)
        seconds = 0
        if status == TOO_MANY_REQUESTS:
            count = self.refusals[key] = min(self.refusals.get(key, 0) + 1, 16)
            seconds = min(pacing.penalty_max_seconds, pacing.penalty_seconds * 2 ** (count - 1))
        elif status < 400:
            self.refusals.pop(key, None)
        seconds = max(seconds, asked)
        for old in [old for old, until in self.rest.items() if until <= now]:
            del self.rest[old]
        if seconds <= 0:
            return None
        until = now + seconds
        self.rest[key] = max(self.rest.get(key, 0), until)
        return until if seconds > self.window(site) else None

    def report(self, sites):
        """Per site: its pacing settings and the IPs resting now (seconds left, refusals in a row)."""
        now = self.wall_clock()
        report = {}
        for site in sites:
            pacing = site.pacing
            report[site.name] = {
                'per_ip_seconds': pacing.per_ip_seconds, 'site_seconds': pacing.site_seconds,
                'penalty_seconds': pacing.penalty_seconds, 'penalty_max_seconds': pacing.penalty_max_seconds,
                'resting': [{'exit': ip, 'host': host, 'seconds': round(until - now),
                             'refusals': self.refusals.get((name, ip, host), 0)}
                            for (name, ip, host), until in sorted(self.rest.items())
                            if name == site.name and until > now]}
        return report
