"""Sites the session service issues sessions for, and the HTTP adapter it opens them with.

Each site has its own domains, the page the provider opens before issuing a
session and, where the site has no resource policy, the CAPTCHA type its solver
needs. What a site's pages say is never read: a page is accepted when no
protection answers, and the provider's own check page must also load (2xx), at its
own address or where the site redirects it within its domains.
"""
from dataclasses import dataclass

from problem_solvers.resources import fiverr, upwork


@dataclass(frozen=True)
class Pacing:
    """How fast the gateway may ask a site: spacing and rests. Throughput only.

    ``per_ip_seconds``: between two requests on one exit IP. ``site_seconds``:
    between any two requests to the site. A ``429 Too Many Requests`` rests that
    IP for that host for ``penalty_seconds``, doubling with each 429 in a row up
    to ``penalty_max_seconds``; a status below 400 starts the count again.
    ``Retry-After`` on any answer is honoured up to ``retry_after_max_seconds``.
    No other status is read: what a site means by its 401, 403 or 404 is the
    client's business. A protection's challenge or block is the session
    service's call (solve or replace), not pacing.
    """
    per_ip_seconds: float = 0
    site_seconds: float = 0
    penalty_seconds: float = 120
    penalty_max_seconds: float = 1800
    retry_after_max_seconds: float = 3600


@dataclass(frozen=True)
class Site:
    name: str
    domains: tuple
    check_url: str
    solvable: bool = True
    challenge_type: str = 'auto'
    pacing: Pacing = Pacing()


SITES = {site.name: site for site in (
    # Gig media (video chunks by Range, images) is served from Cloudinary: the
    # site's sessions include it so /v1/fetch can get it.
    Site('fiverr', (*fiverr.domains, 'fiverr-res.cloudinary.com'), fiverr.prepare_url),
    # The values the collectors paced themselves with (fl-curiosity upwork/polite.py RateGate).
    Site('upwork', upwork.domains, upwork.prepare_url,
         pacing=Pacing(per_ip_seconds=15, site_seconds=1, penalty_seconds=120, penalty_max_seconds=1800)),
    # Freelancehunt's public API answers without a challenge while its pages ask for one, so it
    # is a site of its own: its sessions never wait for a paid solve. It stands before
    # `freelancehunt`, whose domains cover this host too: the first match wins.
    Site('freelancehunt-api', ('api.freelancehunt.com',),
         'https://api.freelancehunt.com/v2/projects?page%5Bsize%5D=1', solvable=False,
         pacing=Pacing(per_ip_seconds=5, site_seconds=1, penalty_seconds=1800, penalty_max_seconds=1800)),
    # No resource policy (resources/freelancehunt holds only its solver entry), so its
    # Cloudflare type is named here.
    # Pacing: the collectors' values (fl-curiosity freelancehunt/internals/polite.py).
    Site('freelancehunt', ('freelancehunt.com',), 'https://freelancehunt.com/',
         challenge_type='cloudflare',
         pacing=Pacing(per_ip_seconds=5, site_seconds=1, penalty_seconds=1800, penalty_max_seconds=1800)),
    # No solver for Google's CAPTCHA: a challenged route is replaced (policy).
    # google.com admits the /sorry/ and consent redirects so they can be seen.
    # Linked requests (explore -> widget data) share one session by the
    # gateway's ``key``: one IP and one cookie jar for the token they pass on.
    # Its routes come from Tor first: the route provider chooses so by these domains (D-124).
    Site('trends', ('trends.google.com', 'google.com'), 'https://trends.google.com/trends/?geo=US',
         solvable=False),
)}
