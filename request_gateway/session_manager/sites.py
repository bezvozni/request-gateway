"""Sites the session service issues sessions for, and the HTTP adapter it opens them with.

Each site has its own domains, the page the provider opens before issuing a
session and, where the site has no resource policy, the CAPTCHA type its solver
needs. What a site's pages say is never read: a page is accepted when no
protection answers, and the provider's own check page must also load (2xx), at its
own address or where the site redirects it within its domains.
"""
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from request_gateway.checkers.challenges import google_gate, page_challenge
from request_gateway.session_manager.resource_http import HTTPResourceAdapter
from request_gateway.session_manager.resources import classify_challenge, fiverr, upwork
from request_gateway.shared.domains import under_any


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

# Redirects followed from a check page, as many as the gateway follows for a client's page.
CHECK_PAGE_REDIRECTS = 5

# Google's gates (/sorry/, consent, "Sorry...") are read on these hosts.
_GOOGLE = SITES['trends'].domains


def classify(url, status, headers, body):
    """The provider's own verdict on a response: None, 'challenge' or 'blocked'.

    Only a protection's own signals count (Cloudflare, PerimeterX, Google's
    gates). A bare status such as 401 or 403 is the site's answer to this URL
    and goes to the client as a page: the gateway does not read what a site
    means by it (Upwork's private job is a 403, for one).
    """
    if within(url, _GOOGLE):
        return google_gate(url, status, body or '')
    state = classify_challenge(url, status, headers or {}, body or '')
    if state is None:
        state = page_challenge(url, status, body or '')
    return state if state in ('challenge', 'blocked') else None


def within(url, domains):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').encode('idna').decode()
    except (ValueError, UnicodeError, AttributeError):
        return False
    return (parts.scheme == 'https' and bool(host) and not parts.username and not parts.password
            and parts.port in (None, 443)
            and under_any(host, domains))


class SiteAdapter(HTTPResourceAdapter):
    """Open one URL of a site on a route; accept it when it is not a challenge or block.

    No site's content is read: the gateway knows of a site only its
    throughput and its protection. A URL where a client met a CAPTCHA is accepted
    once the provider's classifier sees no challenge or block, whatever status the
    site answers with. The site's check page, which the provider opens itself to
    issue a session, must also answer 2xx. A site may send its check page on, for example
    to the language version for the exit IP's country: redirects within the site's
    domains are followed, and the page they lead to is the one read.
    """

    def __init__(self, site, url, *, domains, acceptance_seconds, service='auto'):
        self.site = site
        # The CAPTCHA service the session manager chose for this session ('auto': catalog default).
        self.solver_service = service
        self.check_page = url == site.check_url
        self.answered_url = url   # where the answer being read came from
        super().__init__(url, accept=self._accept, acceptance_seconds=acceptance_seconds,
                         domains=domains, timeout=30)

    def _answer(self, context):
        self.answered_url = self.target_url
        response = super()._answer(context)
        for _ in range(CHECK_PAGE_REDIRECTS if self.check_page else 0):
            location = response.headers.get('Location') if 300 <= response.status_code < 400 else None
            url = urljoin(self.answered_url, location) if location else None
            if not within(url, self.site.domains):
                break
            response.close()
            self.answered_url = url
            response = self._get(context, url)
        return response

    def _accept(self, response):
        state = classify(self.answered_url, response.status_code, response.headers, response.text)
        if state is not None:
            return {'accepted': False, 'reason': state}
        if self.check_page and not 200 <= response.status_code < 300:
            return {'accepted': False, 'reason': 'check_page_status'}
        return True

    def managed_options(self, context):
        options = super().managed_options(context)
        if self.site.challenge_type != 'auto' or self.solver_service != 'auto':
            from request_gateway.session_manager.solving import create_solver
            options['solver'] = create_solver(self.target_url, challenge_type=self.site.challenge_type,
                                              service=self.solver_service,
                                              allowed_domains=(urlsplit(self.target_url).hostname,))
        return options
