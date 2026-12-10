"""The gateway's one exception: a fetch that returned no page.

``gateway.py`` and ``pool.py`` both raise it, and ``gateway.py`` imports the pool, so
it has a module of its own below both. ``gateway.py`` still exports it:
``from request_gateway.gateway import FetchFailed`` keeps working.
"""


class FetchFailed(RuntimeError):
    """A fetch that returned no page.

    ``outcome``: 'unavailable' (503: no session, route or capacity now, or the
    gateway is stopping; the client waits and does not count an attempt) or
    'failed' (the client queues the URL for a later try, or fixes its request
    when ``retryable`` is false). ``reason``: why the gateway dropped the
    sessions it tried, when it did: 'challenge', 'blocked' or 'rate_limited'. ``retry_after``:
    seconds, when the gateway knows them.
    """

    def __init__(self, code, status=502, retryable=True, *, reason=None, retry_after=None):
        self.code, self.status, self.retryable = code, status, retryable
        self.reason, self.retry_after = reason, retry_after
        super().__init__(code)

    @property
    def outcome(self):
        return 'unavailable' if self.status == 503 else 'failed'
