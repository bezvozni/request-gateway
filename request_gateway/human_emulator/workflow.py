"""Shared solver selection, credential access and route-domain preparation.

A ``Workflow`` knows the sites through what the session manager gives it:
a ``Catalog`` of their adapters and ``policy(target)``, a site's policy (``name``,
``domains``, ``challenge_type``, ``proxy_domains``, ``cookie_scope(url)``) or
None for a target no site owns.
"""
from urllib.parse import urlsplit

from request_gateway.human_emulator import credentials
from request_gateway.human_emulator.errors import SolverError
from request_gateway.shared.domains import under, under_any

IP_DOMAIN = 'api.ipify.org'


class Workflow:
    """Choose a solver, load its key and name the domains of its grant, for the sites given."""

    def __init__(self, catalog, policy):
        self.catalog, self.policy = catalog, policy

    def _host(self, target):
        if not isinstance(target, str):
            raise SolverError('challenge_target_invalid')
        policy = self.policy(target)
        if policy is not None and target == policy.name:
            return policy.domains[0]
        try:
            parsed = urlsplit(target if '://' in target else 'https://' + target)
            host = parsed.hostname
            valid = (parsed.scheme == 'https' and host and not parsed.username
                     and not parsed.password and parsed.port in (None, 443))
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise SolverError('challenge_target_invalid')
        return host

    def _selection(self, target, challenge_type, allowed_domains, service='auto'):
        host = self._host(target)
        policy = self.policy(host)
        if allowed_domains is not None and not under_any(host, allowed_domains):
            raise SolverError('challenge_target_not_allowed')
        if challenge_type == 'auto':
            if policy is None:
                raise SolverError('challenge_type_required')
            challenge_type = policy.challenge_type
        elif policy is not None and challenge_type != policy.challenge_type:
            raise SolverError('challenge_type_conflict')
        if challenge_type == 'cloudflare':
            # Google's reCAPTCHA workflow needs tokens; this adapter handles Cloudflare cookies.
            if under(host, 'google.com'):
                raise SolverError('challenge_type_unsupported')
            known = policy is not None and policy.challenge_type == 'cloudflare'
            if not known and allowed_domains is None:
                raise SolverError('challenge_target_allowlist_required')
            domains = policy.domains if known else (host,)
            assets = (policy.proxy_domains if known
                      else ('challenges.cloudflare.com',))
        elif challenge_type == 'perimeterx' and policy is not None and policy.challenge_type == 'perimeterx':
            domains, assets = policy.domains, policy.proxy_domains
        else:
            raise SolverError('challenge_type_unsupported')
        if allowed_domains is not None:
            permitted = tuple(domain for domain in domains if under_any(domain, allowed_domains))
            if policy is not None:
                # The solver's browser still visits the resource's own other hosts
                # (Upwork: upwork.com next to www.upwork.com; refused 16 times on
                # 29.11.2026. Fiverr: relay.fiverr.com next to www.fiverr.com; refused
                # on 6 solves on 30.11.2026). They stay in the external grant as
                # solver assets only. A policy here always matches challenge_type.
                assets = tuple(dict.fromkeys((*assets, *(d for d in domains if d not in permitted))))
            domains = permitted
        solver_type = self.catalog.select_solver(challenge_type, service,
                                                 resource=self.catalog.resource_for(host))
        return solver_type, domains, assets

    def create_solver(self, target, *, challenge_type='auto', service='auto', allowed_domains=None, **options):
        """Select an implemented challenge type and load its protected key locally.

        Known domains have one configured type. Select one service for that type;
        auto uses the catalog default, without retrying another service. Other
        explicitly allowed targets require an explicit type. No task is sent here.
        """
        solver_type, domains, assets = self._selection(target, challenge_type, allowed_domains, service)
        solver = solver_type(credentials.load(solver_type.service), **options)
        # A service may need its own endpoints through the same grant (proxy checks).
        assets = tuple(dict.fromkeys((*assets, *getattr(solver_type, 'service_proxy_domains', ()))))
        solver.domains, solver.proxy_domains = domains, assets
        return solver

    def session_domains(self, domains, *, solve_challenges=False, solver=None, challenge_type='auto',
                        service='auto'):
        """Prepare the same bounded target/protection domain set for either client.

        ``service`` names the CAPTCHA service the grant is prepared for ('auto': the
        catalog default); its own endpoints join the grant.
        """
        domains = tuple(dict.fromkeys(domains))
        for domain in domains:
            if self._host(domain) != domain:
                raise SolverError('challenge_domains_invalid')
        if solver is None and not solve_challenges:
            return domains
        assets = [IP_DOMAIN]
        if solver is not None:
            # The solver's browser also visits the resource's own hosts that the
            # client did not list (Upwork: upwork.com beside www.upwork.com).
            assets.extend(getattr(solver, 'domains', ()))
            assets.extend(getattr(solver, 'proxy_domains', ()))
        else:
            for domain in domains:
                if challenge_type == 'auto' and self.policy(domain) is None:
                    # A generic browser may prepare a Cloudflare widget route, but
                    # create_solver still requires its actual type before payment.
                    assets.append('challenges.cloudflare.com')
                    try:
                        # A resource-bound service may still need its own endpoints (CapSolver).
                        solver_type = self._selection(domain, 'cloudflare', domains, service)[0]
                        assets.extend(getattr(solver_type, 'service_proxy_domains', ()))
                    except SolverError:
                        pass
                else:
                    # Same grant shape as create_solver: the resource's own hosts and
                    # the selected service's own endpoints (CapSolver: cloudflare.com).
                    solver_type, own, protection = self._selection(domain, challenge_type, domains, service)
                    assets.extend(protection)
                    assets.extend(getattr(solver_type, 'service_proxy_domains', ()))
        return tuple(dict.fromkeys((*domains, *assets)))

    def cookie_scope(self, url):
        """Where a solution's cookies go: the site's own scope, else the host without ``www.``."""
        policy = self.policy(url)
        if policy is not None:
            return policy.cookie_scope(url)
        return '.' + urlsplit(url).hostname.removeprefix('www.'), '/'


def solver_credentials_present():
    """Report local configuration only; never decrypt or query an account."""
    return {service: credentials.configured(service) for service in credentials.ENV_NAMES}
