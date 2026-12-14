"""Production handle: one ResourceSession of a site URL on a route.

Issuing a session opens the site's check page on the route the session manager took
for it: the ResourceSession opens a curl_cffi Chrome context through it, checks
the page and solves a CAPTCHA if one comes. Re-solving on a client's URL uses the same
route and context: the solution's cookies and User-Agent land in the same context, so
``snapshot`` hands them to the client.
"""
from request_gateway.session_manager.resource_session import ResourceSession
from request_gateway.session_manager.sites import SiteAdapter

_COOKIE_FIELDS = ('name', 'value', 'domain', 'path', 'secure', 'expires')


class ResourceHandle:
    def __init__(self, site, url, *, hub, domains, ttl_seconds, route, grants=None, context=None,
                 adapter=None, service='auto'):
        self.service = service
        self.adapter = adapter or SiteAdapter(site, url, domains=domains, acceptance_seconds=ttl_seconds,
                                              service=service)
        self.session = ResourceSession(site.name, adapter=self.adapter, hub=hub, grants=grants, route=route,
                                       context=context, solve_challenges=site.solvable,
                                       ttl_seconds=ttl_seconds)

    @property
    def route(self):
        return self.session.route or {}

    @property
    def context(self):
        return self.session._context

    @property
    def solved(self):
        return bool(self.session.challenge_status['attempted'])

    @property
    def solve_report(self):
        """The solve's service, protection, seconds, outcome and error code; None: no solve."""
        return self.session.solve

    async def open(self):
        await self.session.open_async()

    def snapshot(self):
        state = self.adapter.snapshot(self.context)['state']
        return {'cookies': [{field: cookie.get(field) for field in _COOKIE_FIELDS}
                            for cookie in state.get('cookies', ())],
                'user_agent': state.get('user_agent')}

    async def close(self):
        await self.session.close_async()


def make_handle(site, url, **options):
    return ResourceHandle(site, url, **options)
