"""How Capzy solves PerimeterX: AntiPerimeterXTask, _px* cookies and their UA back."""
from urllib.parse import unquote, urlsplit

from request_gateway.human_emulator.common import client_user_agent, solution_cookies
from request_gateway.human_emulator.errors import SolverError
from request_gateway.human_emulator.solvers.capzy import CapzyClient


class PerimeterXCapzy(CapzyClient):
    """AntiPerimeterXTask: our route's external proxy at the solver, _px* cookies and their UA back."""

    challenge_type = 'perimeterx'

    def _solve(self, url, proxy_url):
        proxy = urlsplit(proxy_url)
        if proxy.scheme != 'http' or not proxy.hostname or not proxy.port:
            raise SolverError('solver_target_or_proxy_invalid')
        task = {'type': 'AntiPerimeterXTask', 'websiteURL': url, 'proxyType': 'http',
                'proxyAddress': proxy.hostname, 'proxyPort': proxy.port,
                # Documented optional field: solve as the client that will use the cookies.
                'userAgent': client_user_agent()}
        if proxy.username:
            task['proxyLogin'] = unquote(proxy.username)
            task['proxyPassword'] = unquote(proxy.password or '')
        task_id, result = self._create(task)
        solution = self._result(task_id, result)
        # _px3 rotates about every 60 s (Capzy README); the page is fetched right after.
        return self._solution({'cookies': solution_cookies(solution, '_px3'), 'user_agent': solution.get('userAgent'),
                               'expires_in': 60})
