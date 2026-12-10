"""How CapSolver solves Cloudflare: AntiCloudflareTask, cf_clearance and its UA back."""
from urllib.parse import urlsplit

from request_gateway.human_emulator.common import client_user_agent
from request_gateway.human_emulator.solvers.capsolver import CapSolverClient


class CloudflareCapSolver(CapSolverClient):
    """AntiCloudflareTask: Hub proxy at the solver, cf_clearance and its UA back."""

    challenge_type = 'cloudflare'
    proxy_domains = ('challenges.cloudflare.com',)
    # CapSolver first checks the proxy through Cloudflare's own sites: refused
    # destinations of its solves on 29.11.2026 were api.cloudflare.com, then
    # developers.cloudflare.com (ERROR_PROXY_CONNECT_REFUSED each time).
    # Added to every resource's proxy_domains when this service is selected.
    service_proxy_domains = ('cloudflare.com',)

    def _solve(self, url, proxy_url):
        proxy = urlsplit(proxy_url)
        # Documented optional userAgent: solve as the client that will use the cookie.
        task = {'type': 'AntiCloudflareTask', 'websiteURL': url,
                'proxy': proxy.scheme + '://' + proxy.netloc, 'userAgent': client_user_agent()}
        # Documented optional html (the 403 challenge page). On Freelancehunt
        # 29.11.2026: 1 of 5 cookies accepted without it, 3 of 3 with it.
        if isinstance(self.challenge_html, str) and self.challenge_html:
            task['html'] = self.challenge_html
        task_id, result = self._create(task)
        solution = self._result(task_id, result)
        cookies = solution.get('cookies')
        if isinstance(cookies, list):
            cookies = {item.get('name'): item.get('value') for item in cookies if isinstance(item, dict)}
        cookies = {key: value for key, value in cookies.items()
                   if key == 'cf_clearance'} if isinstance(cookies, dict) else {}
        if not cookies and isinstance(solution.get('token'), str):
            cookies = {'cf_clearance': solution['token']}
        return self._solution({'cookies': cookies, 'user_agent': solution.get('userAgent'),
                               'expires_in': 120})
