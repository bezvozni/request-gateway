"""How The Impulse solves PerimeterX: its control API takes the site by name."""
from request_gateway.human_emulator.solvers.the_impulse import ImpulseClient


class PerimeterXImpulse(ImpulseClient):
    challenge_type = 'perimeterx'

    def _solve(self, url, proxy_url):
        # The Impulse names its sites as our resources do ('fiverr').
        return self._solve_site(self.resource, proxy_url)
