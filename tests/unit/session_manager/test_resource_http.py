"""Native curl context/cookie regression with isolated response fixtures."""
from http.cookiejar import Cookie
import json
import time
import unittest
from unittest.mock import Mock, patch

from request_gateway.session_manager.resource_http import HTTPResourceAdapter, HTTPResourceError


class HTTPResourceTests(unittest.TestCase):
    """The HTTP site adapter: what it accepts as the site's answer, on which context (D-042)."""

    def setUp(self):
        self.now = time.time()
        self.route = {'proxy_url': 'http://fixture:private-test-credential@127.0.0.1:19999',
                      'ends_at': self.now + 300}
        self.accept = Mock(side_effect=lambda response: {'accepted': 'authorized' in response.text,
                            'reason': None if 'authorized' in response.text else 'challenge'})
        self.adapter = HTTPResourceAdapter('https://www.example.org/account',
            accept=self.accept, acceptance_seconds=60, domains=('example.org',), clock=lambda: self.now)
        self.context = self.adapter.open_context(self.route)
        self.addCleanup(self.context.close)

    def cookie(self, *, name='session', domain='www.example.org', host_only=True,
               expires=None, path='/account', rest=None):
        return Cookie(version=0, name=name, value='private-cookie-fixture',
            port=None, port_specified=False, domain=domain,
            domain_specified=not host_only, domain_initial_dot=domain.startswith('.'),
            path=path, path_specified=True, secure=True, expires=expires,
            discard=expires is None, comment=None, comment_url=None,
            rest=rest or {'HttpOnly': None, 'SameSite': 'Strict', 'Partitioned': None}, rfc2109=False)

    def response(self, text='authorized', status=200):
        return Mock(text=text, status_code=status)

    def test_context_has_only_route_proxy_and_stable_target_engine_identity(self):
        self.assertFalse(self.context.trust_env)
        self.assertEqual(self.context.proxies, {scheme: self.route['proxy_url'] for scheme in ('http', 'https')})
        self.assertEqual(self.adapter.domains, ('example.org', 'api.ipify.org'))
        identical = HTTPResourceAdapter('https://www.example.org/account', accept=self.accept,
            acceptance_seconds=60, domains=('example.org',))
        other = HTTPResourceAdapter('https://www.example.org/other', accept=self.accept,
            acceptance_seconds=60, domains=('example.org',))
        self.assertEqual(self.adapter.identity, identical.identity)
        self.assertNotEqual(self.adapter.identity, other.identity)
        self.assertNotIn('private-test-credential', self.adapter.identity)

    def test_ip_observation_uses_same_context_without_redirects(self):
        response = self.response('8.8.8.8')
        with patch.object(self.context, 'get', return_value=response) as get:
            self.assertEqual(self.adapter.observe_ip(self.context), '8.8.8.8')
        get.assert_called_once_with('https://api.ipify.org/', timeout=30, allow_redirects=False)
        response.close.assert_called_once()

    def test_borrowed_context_binding_and_original_deadline_are_validated(self):
        from curl_cffi import requests
        borrowed = requests.Session(trust_env=False,
            proxies={scheme: self.route['proxy_url'] for scheme in ('http', 'https')})
        self.addCleanup(borrowed.close)
        self.assertFalse(hasattr(borrowed, '_resource_http_expires_at'))
        self.assertTrue(self.adapter.validate_context(borrowed, self.route))
        self.assertEqual(borrowed._resource_http_expires_at, self.route['ends_at'])
        borrowed._resource_http_expires_at = self.now+20
        self.assertTrue(self.adapter.validate_context(borrowed, self.route))
        self.assertEqual(borrowed._resource_http_expires_at, self.now+20)

    def test_a_route_without_an_end_binds_a_context_with_no_route_deadline(self):
        # A VPN route has no fixed end.
        route = dict(self.route, ends_at=None)
        context = self.adapter.open_context(route)
        self.addCleanup(context.close)
        self.assertEqual(context._resource_http_expires_at, float('inf'))
        self.assertTrue(self.adapter.validate_context(context, route))

    def test_direct_environment_or_wrong_proxy_context_is_rejected_despite_same_ip(self):
        from curl_cffi import requests
        for trust_env, proxies in ((True, {'http': self.route['proxy_url'], 'https': self.route['proxy_url']}),
                                   (False, {}),
                                   (False, {'http': self.route['proxy_url']}),
                                   (False, {'http': self.route['proxy_url'], 'https': 'http://other:password@127.0.0.1:19998'})):
            with self.subTest(trust_env=trust_env, proxies=proxies):
                borrowed = requests.Session(trust_env=trust_env, proxies=proxies)
                try:
                    # A matching address alone cannot authorize an incorrectly routed context.
                    with patch.object(self.adapter, 'observe_ip', return_value='8.8.8.8'):
                        with self.assertRaisesRegex(HTTPResourceError, '^resource_http_binding_invalid$'):
                            self.adapter.validate_context(borrowed, self.route)
                    self.assertFalse(hasattr(borrowed, '_resource_http_expires_at'))
                finally:
                    borrowed.close()

    def test_ip_observation_rejects_redirect_nonpublic_and_bad_body(self):
        for response in (self.response('8.8.8.8', 302), self.response('127.0.0.1'), self.response('garbage')):
            with self.subTest(response=response), patch.object(self.context, 'get', return_value=response):
                with self.assertRaisesRegex(HTTPResourceError, '^resource_http_ip_check_failed$'):
                    self.adapter.observe_ip(self.context)
            response.close.assert_called_once()

    def test_acceptance_checks_content_including_http200_challenge(self):
        """An HTTP 200 challenge is not accepted, and its page goes with the verdict (D-120)."""
        response = self.response('captcha form', 200)
        with patch.object(self.context, 'get', return_value=response) as get:
            result = self.adapter.validate(self.context, 'test-account')
        # The challenge page travels with the result for solvers that use it (CapSolver html).
        self.assertEqual(result, {'accepted': False, 'resource': 'test-account',
                                 'expires_at': self.now+60, 'reason': 'challenge', 'status': 200,
                                 'challenge_html': 'captcha form'})
        self.accept.assert_called_once_with(response)
        get.assert_called_once_with(self.adapter.target_url, timeout=30, allow_redirects=False)
        response.close.assert_called_once()

    def test_bool_acceptance_is_explicit_and_deadline_is_bounded(self):
        self.accept.side_effect = None
        self.accept.return_value = True
        with patch.object(self.context, 'get', return_value=self.response()):
            self.assertTrue(self.adapter.validate(self.context, 'test')['accepted'])
        self.accept.return_value = {'accepted': True, 'expires_at': self.now+20}
        with patch.object(self.context, 'get', return_value=self.response()):
            self.assertEqual(self.adapter.validate(self.context, 'test')['expires_at'], self.now+20)
        self.accept.return_value = {'accepted': True, 'expires_at': self.now+9999}
        self.context._resource_http_expires_at = self.now+10
        with patch.object(self.context, 'get', return_value=self.response()) as get:
            self.assertEqual(self.adapter.validate(self.context, 'test')['expires_at'], self.now+10)
        self.assertEqual(get.call_args.kwargs['timeout'], 10)

    def test_invalid_acceptance_is_not_coerced(self):
        self.accept.side_effect = None
        for value in ({'accepted': 'yes'}, {'accepted': True, 'expires_at': float('nan')},
                      {'accepted': False, 'reason': '<private body>'}, None):
            self.accept.return_value = value
            with self.subTest(value=value), patch.object(self.context, 'get', return_value=self.response()):
                with self.assertRaises(HTTPResourceError):
                    self.adapter.validate(self.context, 'test')

    def test_native_cookie_snapshot_keeps_full_scope_and_flags_as_json(self):
        cookies = [self.cookie(), self.cookie(name='persistent', domain='.example.org', host_only=False,
                                              expires=int(self.now+40), path='/exact')]
        for cookie in cookies:
            self.context.cookies.jar.set_cookie(cookie)
        self.context.headers['User-Agent'] = 'fixture-agent'
        snapshot = self.adapter.snapshot(self.context)
        self.assertEqual(snapshot['expires_at'], int(self.now+40))
        state = snapshot['state']
        self.assertEqual(json.loads(json.dumps(state)), state)
        first, second = state['cookies']
        self.assertFalse(first['domain_specified'])
        self.assertFalse(first['domain_initial_dot'])
        self.assertTrue(first['discard'])
        self.assertEqual(first['path'], '/account')
        self.assertEqual(first['rest'], {'HttpOnly': None, 'SameSite': 'Strict', 'Partitioned': None})
        self.assertTrue(second['domain_initial_dot'])
        self.assertEqual(second['path'], '/exact')
        self.assertEqual(state['user_agent'], 'fixture-agent')

    def test_session_cookie_missing_expiry_keeps_original_route_bound(self):
        self.context.cookies.jar.set_cookie(self.cookie())
        snapshot = self.adapter.snapshot(self.context)
        self.assertEqual(snapshot['expires_at'], self.route['ends_at'])
        self.assertIsNone(snapshot['state']['cookies'][0]['expires'])

    def test_snapshot_ignores_already_expired_native_cookie(self):
        self.context.cookies.jar.set_cookie(self.cookie(expires=int(self.now-1)))
        self.assertEqual(self.adapter.snapshot(self.context)['state']['cookies'], [])

    def test_native_request_exception_is_sanitized_and_never_retried(self):
        with patch.object(self.context, 'get', side_effect=RuntimeError(self.route['proxy_url'])) as get:
            with self.assertRaisesRegex(HTTPResourceError, '^resource_http_request_failed$'):
                self.adapter.validate(self.context, 'test')
        get.assert_called_once()

    def test_constructor_requires_acceptance_policy_and_valid_target(self):
        for options in ({'target_url': 'http://www.example.org/account'},
                        {'target_url': 'https://user:password@www.example.org/account'},
                        {'accept': None}, {'acceptance_seconds': float('inf')},
                        {'acceptance_seconds': 0}, {'domains': ('elsewhere.org',)}):
            args = dict(target_url=self.adapter.target_url, accept=self.accept, acceptance_seconds=60)
            args.update(options)
            with self.subTest(options=options), self.assertRaises(HTTPResourceError):
                HTTPResourceAdapter(**args)

    def test_expired_route_rejects_before_request_and_close_uses_owned_context(self):
        self.context._resource_http_expires_at = self.now-1
        with patch.object(self.context, 'get') as get:
            with self.assertRaisesRegex(HTTPResourceError, '^resource_http_route_expired$'):
                self.adapter.validate(self.context, 'test')
        get.assert_not_called()
        self.assertEqual(self.adapter.managed_options(self.context), {'http': self.context})
        context = Mock()
        self.adapter.close_context(context)
        context.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
