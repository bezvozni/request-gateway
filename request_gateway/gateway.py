"""Request gateway over the session service: a client gives a URL, gets the page.

The gateway fetches through a session's own HTTP context (curl_cffi Chrome on the
session's route, with the cookies its CAPTCHA solutions left there). Every answer
goes through the session service's check: a clean page is returned; a CAPTCHA the
provider solved is fetched again; a replaced session is retried on the new one.
Only GET is fetched, so a retry never repeats a side effect. Which session serves
a request is the pool's choice (``pool.py``: keys, one request at a time per
session, idle sessions closed); when the request may go is the pacer's
(``pacing.py``: spacing and rests per site and exit IP).

A client may add request headers (``Range`` for media chunks, ``Accept``, a
site's API headers). The session keeps its identity: headers that would replace
its cookies, User-Agent, Chrome client hints, encoding or connection handling
are refused, not dropped, so a client never believes it sent something it did not.

A new route is checked on every site it serves before the site's sessions get it
(D-142): ``check_new_routes`` opens a pool session on it per site, at most
``FIRST_CHECK_WORKERS`` at a time and in the site's spacing. A request waiting for
the site takes that session; nobody needs it, it goes after ``IDLE_SECONDS`` like
any other. So a site nobody asks for pages gets no first check: its session, and the
solve paid for it, would be thrown away. Neither does a site whose pool is already full of
sessions with a good CAPTCHA solution. A draining gateway starts no first check.

A 429 is the gateway's own business, the same for any site: the request
goes on from another IP within its attempts and wait. When none can serve, the
client gets ``503 rate_limited`` with ``retry_after``: seconds until the first
of the site's IPs resting for that host may send again, the same for every
client and key.

The shared telemetry (``telemetry.py``, D-156) counts each fetch by site and outcome.
Taking a session is the span ``session acquire``; each request to the site is the CLIENT
span ``page fetch``, named by the host and path only: a query may carry a site's token.
Nothing of the trace goes to a site: it gets the same request as without telemetry.
"""
import asyncio
import base64
import math
import re
import time
from urllib.parse import urlsplit

from opentelemetry import trace
from opentelemetry.trace import SpanKind
from opentelemetry.trace import Status
from opentelemetry.trace import StatusCode

from request_gateway.errors import FetchFailed
from request_gateway.pacing import TOO_MANY_REQUESTS, Pacer
from request_gateway.pool import SessionPool
from request_gateway.session_manager.sites import within
from request_gateway.shared.http_retry import retry_after_seconds
from request_gateway.telemetry import GatewayTelemetry, error_type

TEXT_TYPES = ('text/', 'json', 'xml', 'javascript')
BODY_LIMIT = 50 * 1024 * 1024
CHECK_LIMIT = 1024 * 1024

# Client request headers. The session owns who it is and how it connects.
HEADER_COUNT_LIMIT = 32
HEADER_VALUE_LIMIT = 4096
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,100}")
_SESSION_HEADERS = frozenset((
    'host', 'cookie', 'cookie2', 'user-agent', 'accept-encoding', 'content-length', 'expect',
    'connection', 'keep-alive', 'transfer-encoding', 'te', 'trailer', 'upgrade'))
_SESSION_PREFIXES = ('proxy-', 'sec-ch-ua')
RANGE_ENCODING = 'identity;q=1, *;q=0'
# A key or a pool session without a request for this long is let go, the same window as a
# client's session. A session with a CAPTCHA solution stays longer (``pool.py``).
IDLE_SECONDS = 15
# First checks of new routes that run at once; the others wait their turn.
FIRST_CHECK_WORKERS = 2
_TRACER = trace.get_tracer(__name__)


def dropped_reason(check_reason):
    """The client's label for a session the provider dropped: 'blocked' or 'challenge'."""
    return 'blocked' if check_reason == 'blocked' else 'challenge'


def _is_text(content_type):
    content_type = (content_type or '').lower()
    return not content_type or any(part in content_type for part in TEXT_TYPES)


def request_headers(headers):
    """A client's extra request headers, checked: ``{name: value}`` or FetchFailed (400)."""
    if headers is None:
        return {}
    if not isinstance(headers, dict) or len(headers) > HEADER_COUNT_LIMIT:
        raise FetchFailed('invalid_headers', status=400, retryable=False)
    checked, seen = {}, set()
    for name, value in headers.items():
        if (not isinstance(name, str) or not _HEADER_NAME.fullmatch(name) or not isinstance(value, str)
                or len(value) > HEADER_VALUE_LIMIT or any(c in value for c in '\r\n\0')
                or name.lower() in seen):
            raise FetchFailed('invalid_headers', status=400, retryable=False)
        lower = name.lower()
        if lower in _SESSION_HEADERS or lower.startswith(_SESSION_PREFIXES):
            raise FetchFailed('header_not_allowed:' + lower, status=400, retryable=False)
        seen.add(lower)
        checked[name] = value
    return checked


def retry_after(headers, now, limit):
    """Seconds a ``Retry-After`` header asks for (delay or HTTP date), 0 when absent or unreadable."""
    value = next((v for k, v in (headers or {}).items() if str(k).lower() == 'retry-after'), None)
    if value is None:
        return 0
    seconds = retry_after_seconds(value, now)
    return 0 if seconds is None else max(0.0, min(seconds, limit))


class Gateway:
    def __init__(self, service, *, max_sessions_per_site=8, attempts=3, request_timeout=40,
                 wait_seconds=120, min_route_seconds=120, get=None, wall_clock=time.time, nap=None,
                 telemetry=None):
        self.service = service
        self.telemetry = telemetry or GatewayTelemetry()
        self.attempts = attempts
        self.request_timeout, self.wait_seconds = request_timeout, wait_seconds
        self.wall_clock = wall_clock
        self.get = get or self._curl_get
        self.nap = nap or asyncio.sleep
        self.pacer = Pacer(wall_clock)
        self.pool = SessionPool(service, self.pacer, max_sessions_per_site=max_sessions_per_site,
                                min_route_seconds=min_route_seconds, idle_seconds=IDLE_SECONDS,
                                wall_clock=wall_clock, nap=self.nap)
        # First checks of new routes: running or waiting, and how they ended per site.
        self.first_checks = {}     # (site, route id) -> task
        self.first_check_turns = asyncio.Semaphore(FIRST_CHECK_WORKERS)
        self.first_checked = {}    # site -> {'opened': n, 'failed': n, 'skipped': n}
        self.asking = {}           # site -> its page requests in progress
        self.asked = {}            # site -> when its last page request ended
        self.draining = False

    # --- which site ------------------------------------------------------------------
    def site_for(self, url):
        for site in self.service.sites.values():
            if within(url, site.domains):
                return site
        raise FetchFailed('unknown_site', status=400, retryable=False)

    def in_use(self, site):
        """Whether a client asks the site for pages now, or did within ``IDLE_SECONDS``."""
        return (site.name in self.asking
                or self.asked.get(site.name, -math.inf) + IDLE_SECONDS > self.wall_clock())

    # --- a new route's first check ---------------------------------------------
    def check_new_routes(self):
        """Start the first check of each new route on each site it serves; how many started."""
        if self.draining:
            return 0
        started = 0
        for site, route in self.service.first_checks_due():
            key = (site.name, route['id'])
            if key not in self.first_checks:
                self.first_checks[key] = asyncio.create_task(self.first_check(site, route))
                started += 1
        return started

    async def first_check(self, site, route):
        """Open the site on a new route before its sessions get the route (D-142).

        Its turn among ``FIRST_CHECK_WORKERS``, then the site's spacing: the check page is
        a request from the route's IP like any other. The session it opens is the pool's.
        A failure the route is to blame for keeps the route out of the site (the session
        service's rule). A site not in use, or with a full pool of solved sessions, is not
        opened: its next session checks its route itself. Returns the session id, or the
        failure's code."""
        try:
            async with self.first_check_turns:
                if self.draining:
                    return 'draining'
                ip = route.get('exit_ip') or route['id']
                host = urlsplit(site.check_url).hostname
                while True:
                    if not self.in_use(site):
                        self._count_first_check(site, 'skipped')
                        return 'site_not_in_use'
                    if self.pool.stocked(site):
                        self._count_first_check(site, 'skipped')
                        return 'pool_stocked'
                    now = self.wall_clock()
                    at = self.pacer.slot_at(site, ip, host)
                    if at <= now:
                        break
                    await self.nap(min(at - now, 1.0))
                self.pacer.spend_ip(site, ip)
                try:
                    created = await self.service.open_on(site.name, route)
                except Exception as error:
                    code = getattr(error, 'code', None)
                    code = code if isinstance(code, str) else type(error).__name__
                    self._count_first_check(site, 'skipped' if code == 'route_taken' else 'failed')
                    return code
                await self.pool.adopt(created['session_id'])
                self._count_first_check(site, 'opened')
                return created['session_id']
        finally:
            self.first_checks.pop((site.name, route['id']), None)

    def _count_first_check(self, site, outcome):
        counts = self.first_checked.setdefault(site.name, {'opened': 0, 'failed': 0, 'skipped': 0})
        counts[outcome] += 1

    def first_check_report(self):
        """Checks running or waiting their turn, and per site how they ended."""
        return {'pending': len(self.first_checks), 'workers': FIRST_CHECK_WORKERS,
                'sites': {name: dict(counts) for name, counts in self.first_checked.items()}}

    # --- pacing: the pacer keeps the times, the gateway waits ------------------
    async def _pace(self, site, session_id, host, deadline):
        """Wait out the site's and the IP's ordinary spacing, then take the next slot.

        A longer wait is not made: the client hears at once when to come back."""
        while True:
            session = self.service.sessions.get(session_id)
            if session is None:
                raise FetchFailed('session_ended', status=503)
            now = self.wall_clock()
            at = self.pacer.slot_at(site, self.pacer.ip(session), host)
            if at <= now:
                self.pacer.spend(site, session)
                return
            if at > min(now + self.pacer.window(site), deadline):
                raise FetchFailed('route_resting', status=503, retry_after=math.ceil(at - now))
            await self.nap(min(at - now, 1.0))

    def _after(self, site, session, host, status, headers):
        """Rest the IP for this host after a 429 or a Retry-After; an answer below 400 resets the count."""
        now = self.wall_clock()
        asked = retry_after(headers, now, site.pacing.retry_after_max_seconds)
        until = self.pacer.after(site, session, host, status, asked, now)
        if until is not None:
            # Longer than ordinary spacing: the site's new sessions avoid this route meanwhile.
            self.service.rest_route(site, session.route_id, until)

    def pacing(self):
        """Per site: its pacing settings and the IPs resting now (seconds left, refusals in a row)."""
        return self.pacer.report(self.service.sites.values())

    async def release_idle(self):
        """Let go of keys nobody asks with any more and close the own sessions nobody uses.

        Returns how many sessions were closed (see ``SessionPool.release_idle``)."""
        return await self.pool.release_idle()

    # --- fetching ------------------------------------------------------------------
    def _curl_get(self, context, url, timeout, headers):
        # curl_cffi lays these over the session's own headers for this request only.
        response = context.get(url, headers=headers or None, timeout=timeout,
                               allow_redirects=True, max_redirects=5)
        content = response.content
        if len(content) > BODY_LIMIT:
            raise FetchFailed('response_too_large', retryable=False)
        return response.status_code, str(response.url), dict(response.headers), content

    async def _get(self, session_id, url, extra):
        session = self.service.sessions[session_id]
        parts = urlsplit(url)
        attributes = {'http.request.method': 'GET', 'server.address': parts.hostname or '',
                      'url.scheme': parts.scheme, 'url.path': parts.path or '/',
                      'gateway.site': session.site.name,
                      'gateway.route.provider': session.handle.route.get('service') or 'unknown'}
        with _TRACER.start_as_current_span('page fetch', kind=SpanKind.CLIENT, attributes=attributes) as span:
            try:
                answer = await asyncio.to_thread(self.get, session.handle.context, url, self.request_timeout, extra)
            except FetchFailed as error:
                span.set_attribute('error.type', error_type(error.code))
                raise
            except Exception as error:
                # Only the class: a client's error text may name the proxy.
                span.set_attribute('error.type', type(error).__name__)
                raise FetchFailed('request_failed:' + type(error).__name__) from None
            span.set_attribute('http.response.status_code', answer[0])
            if answer[0] >= 400:
                span.set_attribute('error.type', str(answer[0]))
                span.set_status(Status(StatusCode.ERROR))
            return answer

    async def _take(self, site, key, host, deadline):
        """A session for the request (``pool.take``) as the span ``session acquire``."""
        attributes = {'gateway.site': site.name, 'gateway.keyed': key is not None}
        with _TRACER.start_as_current_span('session acquire', attributes=attributes) as span:
            try:
                session_id = await self.pool.take(site, key, host, deadline)
            except FetchFailed as error:
                span.set_attribute('error.type', error_type(error.code))
                raise
            session = self.service.sessions.get(session_id)
            if session is not None:
                span.set_attribute('gateway.route.provider', session.handle.route.get('service') or 'unknown')
            return session_id

    def _site_name(self, url):
        try:
            return self.site_for(url).name
        except FetchFailed:
            return 'unknown'

    async def fetch(self, url, *, key=None, headers=None):
        """``headers``: the client's extra request headers (see ``request_headers``).

        A request with a ``key`` is its holder's beat: the key lives while they come."""
        name = self._site_name(url)
        self.asking[name] = self.asking.get(name, 0) + 1
        try:
            with self.pool.key_request(key), self.telemetry.request(name):
                return await self._fetch(url, key=key, headers=headers)
        finally:
            self.asking[name] -= 1
            if not self.asking[name]:
                del self.asking[name]
            self.asked[name] = self.wall_clock()

    async def _fetch(self, url, *, key=None, headers=None):
        extra = request_headers(headers)
        if any(name.lower() == 'range' for name in extra):
            # Byte ranges of a compressed body cannot be decoded: ask for the
            # plain body, as Chrome does for its own media range requests.
            extra['Accept-Encoding'] = RANGE_ENCODING
        site = self.site_for(url)
        host = urlsplit(url).hostname
        deadline = self.wall_clock() + self.wait_seconds
        session_id = await self._take(site, key, host, deadline)
        replaced = solved = False
        dropped = None             # why the last session was solved, replaced or left
        try:
            for attempt in range(self.attempts):
                await self._pace(site, session_id, host, deadline)
                sent, started = self.service.sessions[session_id], self.wall_clock()
                where = (site.name, sent.route_id, sent.handle.route.get('exit_ip'))
                try:
                    status, final, headers, content = await self._get(session_id, url, extra)
                except FetchFailed:
                    self.service.throughput.failure(*where)
                    raise
                self.service.throughput.answer(*where, status, self.wall_clock() - started, len(content))
                text = _is_text(headers.get('content-type') or headers.get('Content-Type'))
                body = content.decode('utf-8', 'replace') if text else ''
                checked = final if within(final, self.service.sessions[session_id].domains) else url
                try:
                    result = await self.service.check(session_id, url=checked, status=status, headers=headers,
                                                      body=body[:CHECK_LIMIT] if text or status != 200 else '')
                except KeyError:
                    # The route went away and the service closed the session meanwhile.
                    self.pool.forget(session_id)
                    session_id = None
                    raise FetchFailed('session_ended', status=503) from None
                action = result['action']
                if action == 'continue' and result.get('reason') != 'solved':
                    session = self.service.sessions[session_id]
                    self._after(site, session, host, status, headers)
                    if status == TOO_MANY_REQUESTS:
                        # The site limits this IP: go on from another one.
                        dropped = 'rate_limited'
                        if attempt + 1 == self.attempts:
                            break
                        left = session_id
                        await self.pool.give_back(session_id)
                        session_id = None
                        session_id = await self._take(site, key, host, deadline)
                        # A key may wait out a short rest on its own session.
                        replaced = replaced or session_id != left
                        continue
                    page = {'outcome': 'page', 'status': status, 'url': final, 'headers': headers,
                            'route': session.route_id,
                            'exit_ip': session.handle.route.get('exit_ip'),
                            'solved': solved, 'replaced': replaced}
                    if text:
                        page['text'] = body
                    else:
                        page['content_base64'] = base64.b64encode(content).decode()
                    return page
                if action == 'continue':
                    solved = True          # cookies are in this context now: fetch again
                    dropped = 'challenge'
                    self.pacer.spend(site, self.service.sessions[session_id])   # the solve loaded the page
                    continue
                dropped = dropped_reason(result.get('reason'))
                if action == 'replaced':
                    replaced = True
                    new_id = result['session']['session_id']
                    self.pool.replace(session_id, new_id, key)
                    session_id = new_id
                    if new_id in self.service.sessions:
                        self.pacer.spend(site, self.service.sessions[new_id])   # its warm-up
                    continue
                self.pool.forget(session_id)
                session_id = None
                raise FetchFailed(result.get('error') or 'session_closed', status=503,
                                  retryable=result.get('retryable', True), reason=dropped)
            if dropped == 'rate_limited':
                raise FetchFailed('rate_limited', status=503, reason=dropped,
                                  retry_after=self.pacer.rest_left(site, host))
            # A challenge or block page is never returned as a page.
            raise FetchFailed('attempts_exhausted', reason=dropped)
        except FetchFailed as error:
            if dropped == 'rate_limited':
                # Another IP could not be had after a 429: the rest decides when to come back.
                error.reason = error.reason or dropped
                if error.retry_after is None:
                    error.retry_after = self.pacer.rest_left(site, host)
            raise
        finally:
            if session_id is not None:
                await self.pool.give_back(session_id)
            else:
                await self.pool.wake()
