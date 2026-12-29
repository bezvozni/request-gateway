"""HTTP context adapter with caller-defined resource acceptance and native cookies."""
from contextlib import closing
from copy import deepcopy
import hashlib
from importlib.metadata import version
import ipaddress
import inspect
import json
import math
import re
import time
from urllib.parse import urlsplit

from request_gateway.session_manager.resources import get_resource_policy
from request_gateway.shared.domains import normalize, under_any


class HTTPResourceError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


_COOKIE_FIELDS = (
    'version', 'name', 'value', 'port', 'port_specified', 'domain',
    'domain_specified', 'domain_initial_dot', 'path', 'path_specified',
    'secure', 'expires', 'discard', 'comment', 'comment_url', 'rfc2109',
)


def _positive(value, code):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise HTTPResourceError(code)
    return value


def _route_end(route):
    """The route's end, or infinity: only a source route (a Tor circuit) has one."""
    end = route.get('ends_at')
    return math.inf if end is None else _positive(end, 'resource_http_route_invalid')


class HTTPResourceAdapter:
    """Own a curl HTTP context. The acceptance callback must inspect target content.

    Snapshot preserves attributes present in the native jar. Attributes already
    discarded by a solver's name/value API cannot be recovered by this adapter.
    """

    def __init__(self, target_url, *, accept, acceptance_seconds, domains=None,
                 timeout=30, clock=time.time, monotonic_clock=time.monotonic):
        try:
            target = urlsplit(target_url)
            valid = (target.scheme == 'https' and target.hostname and not target.username
                     and not target.password and target.port in (None, 443) and not target.fragment)
            host = target.hostname.encode('idna').decode() if valid else None
        except (ValueError, TypeError, AttributeError, UnicodeError):
            valid = False
        if not valid:
            raise HTTPResourceError('resource_http_target_invalid')
        if not callable(accept) or inspect.iscoroutinefunction(accept):
            raise HTTPResourceError('resource_http_acceptor_required')
        self.acceptance_seconds = _positive(acceptance_seconds, 'resource_http_acceptance_limit_invalid')
        self.timeout = _positive(timeout, 'resource_http_timeout_invalid')
        self.target_url, self.accept, self.clock = target_url, accept, clock
        self.monotonic_clock = monotonic_clock
        self.policy = get_resource_policy(target_url)
        try:
            allowed = tuple(normalize(domain) for domain in (domains or (target.hostname,)))
        except (UnicodeError, TypeError):
            raise HTTPResourceError('resource_http_domains_invalid') from None
        if any(not domain or re.search(r'[/\s:*]', domain) for domain in allowed) or not under_any(host, allowed):
            raise HTTPResourceError('resource_http_domains_invalid')
        self.domains = tuple(dict.fromkeys((*allowed, 'api.ipify.org')))
        binding = json.dumps([target_url, self.domains, 'curl_cffi.requests', version('curl_cffi')], ensure_ascii=True)
        self.identity = 'curl-http-' + hashlib.sha256(binding.encode()).hexdigest()

    def open_context(self, route):
        from curl_cffi import requests
        try:
            endpoint = urlsplit(route['proxy_url'])
            expiry = _route_end(route)
            if endpoint.scheme != 'http' or not endpoint.hostname or not endpoint.port:
                raise HTTPResourceError('resource_http_proxy_invalid')
            if expiry <= self.clock():
                raise HTTPResourceError('resource_http_route_expired')
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            if isinstance(error, HTTPResourceError):
                raise
            raise HTTPResourceError('resource_http_route_invalid') from None
        context = requests.Session(impersonate='chrome', trust_env=False,
            proxies={scheme: route['proxy_url'] for scheme in ('http', 'https')})
        try:
            self.validate_context(context, route)
        except BaseException:
            context.close()
            raise
        return context

    def validate_context(self, context, route):
        """Check routing independently of the observed IP, including borrowed contexts."""
        try:
            proxy = route['proxy_url']
            endpoint = urlsplit(proxy) if isinstance(proxy, str) else None
            if endpoint is None or endpoint.scheme != 'http' or not endpoint.hostname or not endpoint.port:
                raise HTTPResourceError('resource_http_binding_invalid')
            expiry = _route_end(route)
            if (getattr(context, 'trust_env', None) is not False
                    or any(context.proxies.get(scheme) != proxy for scheme in ('http', 'https'))):
                raise HTTPResourceError('resource_http_binding_invalid')
            existing = getattr(context, '_resource_http_expires_at', expiry)
            expiry = min(expiry, existing if existing == math.inf else _positive(existing, 'resource_http_route_invalid'))
            if expiry <= self.clock():
                raise HTTPResourceError('resource_http_route_expired')
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            if isinstance(error, HTTPResourceError):
                raise
            raise HTTPResourceError('resource_http_binding_invalid') from None
        context._resource_http_expires_at = expiry
        return True

    def limit_remaining(self, context, seconds):
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
            raise HTTPResourceError('resource_http_budget_invalid')
        deadline = self.monotonic_clock()+seconds
        context._resource_http_deadline = min(getattr(context, '_resource_http_deadline', deadline), deadline)

    def _get(self, context, url):
        remaining = context._resource_http_expires_at - self.clock()
        if hasattr(context, '_resource_http_deadline'):
            remaining = min(remaining, context._resource_http_deadline-self.monotonic_clock())
        if remaining <= 0:
            raise HTTPResourceError('resource_http_route_expired')
        try:
            return context.get(url, timeout=min(self.timeout, remaining), allow_redirects=False)
        except Exception:
            raise HTTPResourceError('resource_http_request_failed') from None

    def observe_ip(self, context):
        with closing(self._get(context, 'https://api.ipify.org/')) as response:
            try:
                address = ipaddress.ip_address(response.text.strip())
                if response.status_code != 200 or not address.is_global:
                    raise ValueError()
            except ValueError:
                raise HTTPResourceError('resource_http_ip_check_failed') from None
            return str(address)

    def _answer(self, context):
        """The response the acceptance is asked about: the target's own, redirects not followed."""
        return self._get(context, self.target_url)

    def validate(self, context, resource):
        with closing(self._answer(context)) as response:
            try:
                result = (self.policy.check_response(response, self.accept)
                          if self.policy is not None else self.accept(response))
            except Exception:
                raise HTTPResourceError('resource_http_acceptance_failed') from None
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise HTTPResourceError('resource_http_acceptance_invalid')
        if type(result) is bool:
            result = {'accepted': result}
        if not isinstance(result, dict) or type(result.get('accepted')) is not bool:
            raise HTTPResourceError('resource_http_acceptance_invalid')
        reason = result.get('reason')
        if reason is not None and (not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', reason)):
            raise HTTPResourceError('resource_http_acceptance_invalid')
        deadline = min(context._resource_http_expires_at, self.clock() + self.acceptance_seconds)
        if 'expires_at' in result:
            deadline = min(deadline, _positive(result['expires_at'], 'resource_http_acceptance_invalid'))
        if deadline <= self.clock():
            raise HTTPResourceError('resource_http_acceptance_expired')
        checked = {'accepted': result['accepted'], 'resource': resource, 'expires_at': deadline,
                   'reason': reason if reason is not None else (None if result['accepted'] else 'not_accepted'),
                   'status': response.status_code}
        html = result.get('challenge_html')
        if checked['reason'] == 'challenge' and not isinstance(html, str):
            # Policies classify without the page; solvers that accept it
            # (CapSolver html) get the same bounded body the check read.
            html = getattr(response, 'text', None)
        if checked['reason'] == 'challenge' and isinstance(html, str):
            checked['challenge_html'] = html[:1048576]
        return checked

    def snapshot(self, context):
        now = self.clock()
        deadline = context._resource_http_expires_at
        cookies = []
        for cookie in context.cookies.jar:
            if cookie.expires is not None:
                if cookie.expires <= now:
                    continue
                deadline = min(deadline, cookie.expires)
            value = {field: getattr(cookie, field) for field in _COOKIE_FIELDS}
            value['rest'] = deepcopy(cookie._rest)
            cookies.append(value)
        if deadline <= now:
            raise HTTPResourceError('resource_http_route_expired')
        state = {'cookies': cookies, 'user_agent': context.headers.get('User-Agent')}
        # Fail closed for attributes that cannot be represented losslessly in JSON.
        try:
            if json.loads(json.dumps(state, allow_nan=False)) != state:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPResourceError('resource_http_state_invalid') from None
        return {'state': state, 'expires_at': deadline}

    def managed_options(self, context):
        return {'http': context}

    def close_context(self, context):
        context.close()
