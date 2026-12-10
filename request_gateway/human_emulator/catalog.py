"""Implemented CAPTCHA adapters, independent of resource/domain policies.

One service may have adapters for several types. Several services may implement
the same type. A ``Catalog`` binds the sites it is given to the solutions of the
services that solve them: the human emulator knows no site of its own, the
session manager gives them. Registration order chooses the default and,
after a configured default, the order in which the session manager falls back to
a site's other services (``service_order``). Nothing here retries, submits a task
or decrypts a credential.
"""
import json
from pathlib import Path

from request_gateway.human_emulator.cloudflare.capsolver import CloudflareCapSolver
from request_gateway.human_emulator.cloudflare.captcha_ai import CloudflareCaptchaAI
from request_gateway.human_emulator.errors import SolverError
from request_gateway.human_emulator.perimeterx.capzy import PerimeterXCapzy
from request_gateway.human_emulator.perimeterx.the_impulse import PerimeterXImpulse

# How each service solves each protection: human_emulator/<protection>/<service>.py.
SOLUTIONS = {(solution.challenge_type, solution.service): solution for solution in (
    CloudflareCaptchaAI, CloudflareCapSolver, PerimeterXImpulse, PerimeterXCapzy)}
# Optional per-resource choice for service='auto', e.g. {"freelancehunt": "capsolver"}.
# Missing, unreadable or unknown entries keep the registration-order default.
SERVICE_DEFAULTS = Path(__file__).parent / 'service-defaults.json'
# Explicitly allowlisted arbitrary Cloudflare targets retain their existing
# generic wire protocol; they do not impersonate a concrete resource adapter.
GENERIC_SOLVERS = (CloudflareCaptchaAI,)


def _bind(site, service):
    """One site's adapter: the solution for its protection with the site's domains."""
    solution = SOLUTIONS[(site.challenge_type, service)]
    name = site.name.title().replace('_', '') + solution.__name__
    return type(name, (solution,), {'__module__': __name__, 'resource': site.name,
                                    'domains': tuple(site.domains),
                                    'proxy_domains': tuple(site.proxy_domains)})


def _configured_default(resource, services):
    try:
        value = json.loads(SERVICE_DEFAULTS.read_text(encoding='utf-8')).get(resource)
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value in services else None


class Catalog:
    """The adapters of the given sites, and the choice among them.

    A site is an entry with ``name``, ``domains``, ``challenge_type``,
    ``proxy_domains`` and ``solvers`` (the services that solve it, the default
    first): the session manager's ``resources/<site>/``. The sites' order and
    each site's ``solvers`` order are the registration order.
    """

    def __init__(self, sites):
        self.solvers = tuple(_bind(site, service) for site in sites for service in site.solvers)

    def bound(self, resource, service):
        """The registered adapter of ``resource`` for ``service``."""
        return next(solver for solver in self.solvers
                    if solver.resource == resource and solver.service == service)

    def resource_for(self, host):
        matches = {(solver.resource, solver.challenge_type)
                   for solver in self.solvers if host in solver.domains}
        if len(matches) > 1:
            raise SolverError('challenge_resource_conflict')
        return next(iter(matches))[0] if matches else None

    def captcha_types(self):
        """Return implemented CAPTCHA types, not every advertised vendor method."""
        return tuple(dict.fromkeys(solver.challenge_type for solver in self.solvers))

    def captcha_services(self, challenge_type):
        """Return services with an implemented adapter for exactly this type."""
        if not isinstance(challenge_type, str) or challenge_type not in self.captcha_types():
            raise SolverError('challenge_type_unsupported')
        return tuple(dict.fromkeys(solver.service for solver in self.solvers
                                   if solver.challenge_type == challenge_type))

    def service_order(self, resource):
        """Services with an adapter for ``resource``: the configured default first, then registration order."""
        services = tuple(dict.fromkeys(solver.service for solver in self.solvers if solver.resource == resource))
        first = _configured_default(resource, services)
        return tuple(dict.fromkeys(((first,) if first else ()) + services))

    def select_solver(self, challenge_type, service='auto', *, resource=None):
        """Choose one adapter before credentials, a route grant or submission."""
        self.captcha_services(challenge_type)
        candidates = tuple(solver for solver in (self.solvers if resource is not None else GENERIC_SOLVERS)
                           if solver.challenge_type == challenge_type
                           and (resource is None or solver.resource == resource))
        services = tuple(dict.fromkeys(solver.service for solver in candidates))
        if not services:
            raise SolverError('challenge_type_unsupported')
        if service == 'auto':
            service = (resource is not None and _configured_default(resource, services)) or services[0]
        if not isinstance(service, str) or service not in services:
            raise SolverError('challenge_service_unsupported')
        return next(solver for solver in candidates if solver.service == service)
