"""SDK for collectors: ask for a page, or take a checked session and report responses.

    from request_gateway.client import SessionClient

    provider = SessionClient()
    page = provider.fetch('https://www.fiverr.com/categories/...')   # the gateway does the rest
    page['status'], page['text']

Or, when a client needs the session itself (a real browser, its own HTTP stack):

    session = provider.create('fiverr')
    http = session.http()                  # curl_cffi Chrome through the session's route
    response = http.get(url)
    if session.check(url, response) == 'replaced':
        http = session.http()              # new route, new IP: start a fresh HTTP client
    ...
    session.close()

While a session is open, this client tells the gateway it is alive: it renews
its sessions every 10 s from a background thread. If the process dies,
the renewals stop and the gateway closes the sessions 15 s later, returning
their routes. ``session.ended`` turns true when the gateway says the session
is gone (a gateway restart, for one).

``check`` sends the response to the provider, which decides with its own rules
whether it is a CAPTCHA or a block. After ``continue`` with a solve, the new
cookies and User-Agent are already applied to the client from ``http()``.
After ``replaced`` the old session is gone; ``session`` now holds the new one.
After ``closed`` no new session could be issued now; ``session.error`` says why.

``fetch`` ends in one of three cases: a page (any status the site gave,
404 included), or a ``SessionError`` whose ``outcome`` is 'unavailable' (wait,
do not count an attempt) or 'failed' (retry the URL later). ``outcome(error)``
also maps a gateway that does not answer at all to 'unavailable':

    try:
        page = provider.fetch(url)
    except Exception as error:
        if outcome(error) == 'unavailable': ...   # error.retry_after when known
"""
import base64
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

API = 'http://127.0.0.1:18890'
BODY_LIMIT = 1024 * 1024
# The gateway ends a session 15 s after its last renewal: renew every 10 s.
RENEW_SECONDS = 10


class SessionError(RuntimeError):
    """An error answer of the gateway: HTTP ``status`` and its ``code``.

    ``outcome`` 'unavailable' or 'failed', ``reason`` ('challenge', 'blocked')
    and ``retry_after`` seconds come from the answer when it has them.
    """

    def __init__(self, status, code, *, retryable=None, outcome=None, reason=None, retry_after=None):
        self.status, self.code = status, code
        self.retryable, self.reason, self.retry_after = retryable, reason, retry_after
        self.outcome = outcome if outcome in ('unavailable', 'failed') else (
            'unavailable' if status == 503 else 'failed')
        super().__init__(f'{status} {code}')


def outcome(error):
    """'unavailable' or 'failed' for an exception from ``fetch``.

    A gateway that does not answer (not running, restarting) is 'unavailable'.
    """
    if isinstance(error, SessionError):
        return error.outcome
    if isinstance(error, (urllib.error.URLError, ConnectionError, TimeoutError)):
        return 'unavailable'
    return 'failed'


class SessionClient:
    def __init__(self, api_url=API, timeout=600):
        self.api_url, self.timeout = api_url.rstrip('/'), timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # Keepalive: the sessions this client renews, and those the gateway said ended.
        self._kept, self._ended, self.renew_seconds = set(), set(), RENEW_SECONDS
        self._keep_lock, self._keep_stop, self._keeper = threading.Lock(), threading.Event(), None

    def call(self, method, path, payload=None, *, timeout=None):
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(self.api_url + path, data=data, method=method,
                                         headers={'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=timeout or self.timeout) as response:
                return json.loads(response.read() or b'{}')
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read() or b'{}')
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            retry_after = body.get('retry_after')
            raise SessionError(error.code, body.get('error', 'http_error'), retryable=body.get('retryable'),
                               outcome=body.get('outcome'), reason=body.get('reason'),
                               retry_after=retry_after if type(retry_after) in (int, float) else None) from None

    def fetch(self, url, *, key=None, headers=None):
        """The page at ``url``: status, final url, headers and ``text`` (or ``content`` bytes).

        ``key`` keeps consecutive requests on one session (one IP, one cookie jar).
        ``headers`` adds request headers such as ``Range`` (a 206 comes back as is);
        the session's cookies, User-Agent and connection headers cannot be replaced.
        Raises SessionError when no session could fetch it; ``code`` says why and
        ``outcome`` whether to wait ('unavailable') or retry later ('failed').
        Nothing to give now is said at once: 'pool_busy', 'key_busy' (the key's
        previous request is still running) or 'route_resting', with ``retry_after``.
        """
        if headers:
            page = self.call('POST', '/v1/fetch', {'url': url, 'headers': dict(headers),
                                                   **({'key': key} if key else {})})
        else:
            query = {'url': url, **({'key': key} if key else {})}
            page = self.call('GET', '/v1/fetch?' + urllib.parse.urlencode(query))
        if 'content_base64' in page:
            page['content'] = base64.b64decode(page.pop('content_base64'))
        return page

    def create(self, site, *, domains=()):
        """A checked session, renewed from this process while it is open.

        It has no fixed end: it lives while this process renews it."""
        return Session(self, self.call('POST', '/v1/sessions', {
            'site': site, 'domains': list(domains)}))

    # --- keepalive -------------------------------------------------------------
    def heartbeat(self, session_ids):
        """Renew sessions: {"alive": [...], "ended": [...]}. A missed beat is retried on the next."""
        return self.call('POST', '/v1/sessions/heartbeat', {'session_ids': list(session_ids)}, timeout=5)

    def keep(self, session_id):
        """Renew the session from a background thread until ``forget`` or its end.

        The thread lives in this process: whatever way the process ends, the renewals
        stop and the gateway closes the session 15 s later."""
        with self._keep_lock:
            self._kept.add(session_id)
            self._ended.discard(session_id)
            if self._keeper is None and not self._keep_stop.is_set():
                self._keeper = threading.Thread(target=self._keepalive, name='gateway-session-keepalive',
                                                daemon=True)
                self._keeper.start()

    def forget(self, session_id):
        with self._keep_lock:
            self._kept.discard(session_id)
            self._ended.discard(session_id)

    def _keepalive(self):
        while True:
            with self._keep_lock:
                if not self._kept or self._keep_stop.is_set():
                    self._keeper = None
                    return
            if self._keep_stop.wait(self.renew_seconds):
                continue
            self.renew()

    def renew(self):
        """One heartbeat for every session this client keeps; returns those the gateway says ended."""
        with self._keep_lock:
            session_ids = list(self._kept)
        if not session_ids:
            return []
        try:
            answer = self.heartbeat(session_ids)
        except Exception:
            return []  # Missed: if the next one is late too, the gateway ends the session.
        ended = [sid for sid in (answer or {}).get('ended') or () if sid in session_ids]
        with self._keep_lock:
            for session_id in ended:
                if session_id in self._kept:
                    self._kept.discard(session_id)
                    self._ended.add(session_id)
        return ended

    def session_ended(self, session_id):
        """True once the gateway said that a session this client renewed is gone."""
        with self._keep_lock:
            return session_id in self._ended

    def stop_keepalive(self):
        """Stop renewing: the kept sessions end 15 s later, as if this process had died."""
        self._keep_stop.set()


class Session:
    def __init__(self, client, data):
        self.client, self.error, self._http = client, None, None
        self._load(data)

    def _load(self, data):
        self.data = data
        self.id, self.site = data['session_id'], data['site']
        self.client.keep(self.id)
        self.proxy_url, self.exit_ip = data['proxy_url'], data.get('exit_ip')
        self.cookies, self.user_agent = data.get('cookies') or [], data.get('user_agent')

    @property
    def ended(self):
        """True once the gateway said this session is gone: open a new one."""
        return self.client.session_ended(self.id)

    def http(self):
        """A curl_cffi Chrome session on this route with the provider's cookies and UA."""
        from curl_cffi import requests
        http = requests.Session(impersonate='chrome', trust_env=False,
                                proxies={'http': self.proxy_url, 'https': self.proxy_url})
        self.apply(http)
        self._http = http
        return http

    def apply(self, http):
        if self.user_agent:
            http.headers['User-Agent'] = self.user_agent
        for cookie in self.cookies:
            http.cookies.set(cookie['name'], cookie['value'], domain=cookie.get('domain') or '',
                             path=cookie.get('path') or '/')

    def check(self, url, response=None, *, status=None, headers=None, body=None):
        """Report one response; returns 'continue', 'replaced' or 'closed'."""
        if response is not None:
            status, headers = response.status_code, dict(response.headers)
            body = response.content
        if isinstance(body, (bytes, bytearray)):
            body = bytes(body[:BODY_LIMIT]).decode('utf-8', 'replace')
        result = self.client.call('POST', f'/v1/sessions/{self.id}/check', {
            'url': url, 'status': status, 'headers': dict(headers or {}), 'body': (body or '')[:BODY_LIMIT]})
        action = result.get('action')
        if action == 'continue' and result.get('reason') == 'solved':
            self.cookies, self.user_agent = result.get('cookies') or [], result.get('user_agent')
            if self._http is not None:
                self.apply(self._http)
        elif action == 'replaced':
            self._http = None
            self.client.forget(self.id)
            self._load(result['session'])
        elif action == 'closed':
            self._http, self.error = None, result.get('error')
            self.client.forget(self.id)
        return action

    def close(self):
        self.client.forget(self.id)
        try:
            self.client.call('DELETE', f'/v1/sessions/{self.id}')
        except SessionError as error:
            if error.status != 404:
                raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
