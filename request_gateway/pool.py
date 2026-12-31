"""The gateway's session pool: which session serves a request.

The pool keeps the gateway's own sessions per site. A ``key`` pins consecutive
requests to one session (one IP, one cookie jar) for multi-step flows such as
Google Trends explore -> widget data. Without a key any idle session of the site
serves the request. One request at a time per session. A key's requests are its
holder's only word that it is still there: after ``idle_seconds`` (the
gateway's ``IDLE_SECONDS``) without one the key is let go. The pool keeps a session
only while it is used: one that served no request for ``idle_seconds`` is closed and
its route goes back. A session with a CAPTCHA solution was paid for, and the next page
would pay again: it stays idle for up to ``SOLVED_IDLE_SECONDS`` while the solution is
younger than ``SOLUTION_SECONDS``. A client's own session (``POST /v1/sessions``) is never
the pool's.

A resting session is skipped (``pacing.py``); a request waits for one that rests
only for ordinary spacing, and the pool opens a new session when more requests
wait than sessions will soon be free. Nothing else is waited for: when nothing
can serve now the client hears it at once, ``503`` with ``retry_after`` when the
gateway knows it.
"""
import asyncio
import contextlib

from request_gateway.errors import FetchFailed
from request_gateway.session_manager.service import SessionUnavailable

# How long a session with a CAPTCHA solution may serve no request before it is closed, and how
# long a solution is good for. Upwork on production, 2026-12-31: a new CAPTCHA came 30 min after
# the solve; the pauses between pages reached 18 min, 95% of them were under 3 min (#45).
SOLVED_IDLE_SECONDS = 15 * 60
SOLUTION_SECONDS = 30 * 60


class SessionPool:
    """The gateway's own sessions per site, the keys pinned to them and which ones serve now."""

    def __init__(self, service, pacer, *, max_sessions_per_site, min_route_seconds, idle_seconds,
                 wall_clock, nap):
        self.service, self.pacer = service, pacer
        self.max_sessions_per_site, self.min_route_seconds = max_sessions_per_site, min_route_seconds
        self.idle_seconds, self.wall_clock, self.nap = idle_seconds, wall_clock, nap
        self.busy = set()
        self.sticky = {}           # key -> session id
        # Keys' liveness: when a request with the key last ended; requests with it now.
        self.key_seen, self.key_inflight = {}, {}
        self.used = {}             # own session id -> when its last request ended
        self.changed = asyncio.Condition()
        self.waiting = {}          # site -> requests waiting for one of its sessions, not opening one

    def _usable(self, session):
        """A route without an end always is; one with an end (a Tor circuit)
        needs time left for a request."""
        ends = session.handle.route.get('ends_at')
        return ends is None or ends - self.wall_clock() > self.min_route_seconds

    def _own(self, site):
        """The gateway's own sessions of the site; a client's session is its holder's."""
        return [sid for sid, s in self.service.sessions.items()
                if s.site is site and s.heartbeat_seconds is None]

    def _solution_good(self, session):
        """Whether the session has a CAPTCHA solution the site should still accept."""
        return (session.solved_at is not None
                and session.solved_at + SOLUTION_SECONDS > self.wall_clock())

    def _idle_window(self, session):
        return SOLVED_IDLE_SECONDS if self._solution_good(session) else self.idle_seconds

    def stocked(self, site):
        """Whether the site has as many own sessions with a good solution as the pool may hold."""
        solved = [sid for sid in self._own(site) if self._solution_good(self.service.sessions[sid])]
        return len(solved) >= self.max_sessions_per_site

    async def take(self, site, key, host, deadline):
        """An idle live session of the site that may send to ``host`` now, or a new one.

        A session resting only for ordinary spacing is worth waiting for; nothing
        else is. The pool opens a session while it has room and more
        requests wait than sessions will soon be free, so one sequential client
        keeps one session (and pays for one CAPTCHA). A full pool whose sessions
        all serve other requests answers ``503 pool_busy`` at once. A key keeps
        its session while it can serve: busy, it answers ``503 key_busy`` at once;
        resting past ordinary spacing or near the end of its route, the key goes
        on with another session. Keyless requests never take a key's session or
        a client's.
        """
        self.waiting[site.name] = self.waiting.get(site.name, 0) + 1
        try:
            while True:
                nap = evict = None
                retire = []
                async with self.changed:
                    now = self.wall_clock()
                    horizon = min(now + self.pacer.window(site), deadline)
                    if key:
                        pinned = self.sticky.get(key)
                        session = self.service.sessions.get(pinned)
                        if session is not None and pinned in self.busy:
                            # One request at a time per session, and no waiting for it.
                            raise FetchFailed('key_busy', status=503)
                        if session is None:
                            self.sticky.pop(key, None)
                        elif not self._usable(session):
                            # Its route ends too soon for a request: a new session.
                            del self.sticky[key]
                            self.busy.add(pinned)
                            retire.append(pinned)
                        else:
                            at = self.pacer.ready_at(site, session, host)
                            if at <= now:
                                self.busy.add(pinned)
                                return pinned
                            if at <= horizon:
                                nap = at - now
                            else:
                                # Its IP rests past ordinary spacing: go on from another one.
                                del self.sticky[key]
                    else:
                        keyed = set(self.sticky.values())
                        own = self._own(site)
                        candidates = [sid for sid in own if sid not in keyed]
                        idle = [sid for sid in candidates
                                if sid not in self.busy and self._usable(self.service.sessions[sid])]
                        ready_at = {sid: self.pacer.ready_at(site, self.service.sessions[sid], host)
                                    for sid in idle}
                        for session_id in idle:
                            if ready_at[session_id] <= now:
                                self.busy.add(session_id)
                                return session_id
                        expired = [sid for sid in candidates if sid not in self.busy
                                   and not self._usable(self.service.sessions[sid])]
                        full = len(own) - len(expired) >= self.max_sessions_per_site
                        soon = [at for at in ready_at.values() if at <= horizon]
                        if full or self.waiting[site.name] <= len(soon):
                            if soon:
                                nap = min(soon) - now
                            elif ready_at:
                                # Full, and the idle sessions rest after refusals: replace one.
                                evict = max(ready_at, key=ready_at.get)
                                self.busy.add(evict)
                            else:
                                # Every session serves another request: say so at once.
                                raise FetchFailed('pool_busy', status=503)
                        else:
                            self.busy.update(expired)
                            retire = expired
                for session_id in retire:
                    try:
                        await self.service.close(session_id, reason='route_ending')
                    finally:
                        await self.give_back(session_id)
                if nap is not None:
                    # Recheck at least every second: a busy session may come back first.
                    await self.nap(min(max(nap, 0.01), 1.0))
                    continue
                if evict is not None:
                    try:
                        await self.service.close(evict, reason='resting')
                    finally:
                        await self.give_back(evict)
                    continue
                # The session it opens is its own: meanwhile it waits for none of the others,
                # so they stay for the requests that do.
                self.waiting[site.name] -= 1
                try:
                    created = await self.service.create(site.name)
                except SessionUnavailable as error:
                    # No route now; if the site's IPs rest for this host, say when one is back.
                    raise FetchFailed(error.code, status=503, retryable=error.retryable,
                                      retry_after=self.pacer.rest_left(site, host)) from None
                finally:
                    self.waiting[site.name] += 1
                session_id = created['session_id']
                if key:
                    self.sticky[key] = session_id
                session = self.service.sessions.get(session_id)
                at = self.pacer.ready_at(site, session, host) if session is not None else 0
                if at > self.wall_clock():
                    # The Hub gave back a route whose IP rests for this host: keep
                    # the route out of new sessions and wait for or replace it.
                    self.service.rest_route(site, session.route_id, at)
                    continue
                # No await since the service stored it: mark it ours before anyone can look.
                self.busy.add(session_id)
                if session is not None:
                    self.pacer.spend(site, session)     # its warm-up was a request from this IP
                return session_id
        finally:
            self.waiting[site.name] -= 1

    async def give_back(self, session_id):
        """The request on this session ended: it is idle from now, or forgotten if it is gone."""
        async with self.changed:
            self.busy.discard(session_id)
            if session_id in self.service.sessions:
                self.used[session_id] = self.wall_clock()
            else:
                self.used.pop(session_id, None)
            self.changed.notify_all()

    async def adopt(self, session_id):
        """A session the gateway opened outside a request (a first check): the pool's, idle from now."""
        async with self.changed:
            self.used[session_id] = self.wall_clock()
            self.changed.notify_all()

    def forget(self, session_id):
        """The session ended under its request: nobody holds it any more."""
        self.busy.discard(session_id)

    def replace(self, session_id, new_id, key):
        """The service replaced the session under its request: the new one serves it, and the key.

        Synchronous, right after the service stored it (see ``take``)."""
        self.busy.discard(session_id)
        self.busy.add(new_id)
        if key:
            self.sticky[key] = new_id

    async def wake(self):
        """Let requests waiting for a session look again."""
        async with self.changed:
            self.changed.notify_all()

    @contextlib.contextmanager
    def key_request(self, key):
        """A request with ``key`` is its holder's beat: the key lives while they come."""
        if key is None:
            yield
            return
        self.key_inflight[key] = self.key_inflight.get(key, 0) + 1
        try:
            yield
        finally:
            self.key_inflight[key] -= 1
            if not self.key_inflight[key]:
                del self.key_inflight[key]
            self.key_seen[key] = self.wall_clock()

    async def release_idle(self):
        """Let go of keys nobody asks with any more and close the own sessions nobody uses.

        A released key's session is the pool's from then on: idle as long as the key
        was, it goes in the same pass, unless its CAPTCHA solution is still good.
        Returns how many sessions were closed."""
        now, closing = self.wall_clock(), []
        async with self.changed:
            for key, seen in list(self.key_seen.items()):
                if key in self.key_inflight or seen + self.idle_seconds > now:
                    continue
                del self.key_seen[key]
                self.sticky.pop(key, None)
            for session_id in [sid for sid in self.used if sid not in self.service.sessions]:
                del self.used[session_id]
            keyed = set(self.sticky.values())
            for session_id, session in self.service.sessions.items():
                if (session.heartbeat_seconds is None and session_id not in self.busy
                        and session_id not in keyed
                        and self.used.get(session_id, session.issued_at)
                        + self._idle_window(session) <= now):
                    self.busy.add(session_id)
                    closing.append(session_id)
        for session_id in closing:
            try:
                await self.service.close(session_id, reason='idle')
            finally:
                await self.give_back(session_id)
        return len(closing)
