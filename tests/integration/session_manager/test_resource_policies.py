"""Pure resource knowledge from retained Upwork/Fiverr response contracts.
D-158: response shapes use original synthetic publication fixtures.
"""
import subprocess
import sys
from types import SimpleNamespace
import unittest

from request_gateway.session_manager.resources import classify_challenge, get_resource_policy
from request_gateway.session_manager.resources import fiverr, upwork

from tests.support import FIXTURES


class ResourcePolicyTests(unittest.TestCase):
    def test_alias_host_and_https_url_lookup(self):
        for policy in (upwork, fiverr):
            for value in (policy.name, policy.name.upper(), policy.domains[0],
                          'https://'+policy.domains[1]+'/resource?page=1'):
                with self.subTest(value=value):
                    self.assertIs(get_resource_policy(value), policy)

    def test_unknown_hosts_suffixes_and_noncanonical_url_hosts_are_not_guessed(self):
        for value in (None, 7, '', 'other.example', 'demo.upwork.com',
                      'upwork.com.evil.example', 'evilupwork.com',
                      'fiverr.com.evil.example', 'https://upwork/resource',
                      'https://fiverr/resource', 'http://upwork.com/',
                      'https://user:pass@upwork.com/', 'https://upwork.com:444/',
                      'https://upwork.com:invalid/', 'upwork.com/resource',
                      'assets.static-upwork.com', 'client.perimeterx.net'):
            with self.subTest(value=value):
                self.assertIsNone(get_resource_policy(value))

    def test_policy_metadata_preserves_existing_resource_and_proxy_scopes(self):
        self.assertEqual(upwork.domains, ('www.upwork.com', 'upwork.com'))
        self.assertEqual(upwork.challenge_type, 'cloudflare')
        self.assertFalse(hasattr(upwork, 'service'))
        self.assertEqual(upwork.proxy_domains, (
            'challenges.cloudflare.com', 'assets.static-upwork.com', 'transcend-cdn.com'))
        self.assertEqual(fiverr.domains, ('www.fiverr.com', 'fiverr.com'))
        self.assertEqual(fiverr.challenge_type, 'perimeterx')
        self.assertFalse(hasattr(fiverr, 'service'))
        self.assertEqual(fiverr.proxy_domains, (
            'px-cdn.net', 'client.perimeterx.net', 'collector-pxk3bezzfo.perimeterx.net',
            'collector-pxk3bezzfo.px-cloud.net', 'collector-pxk3bezzfo.px-client.net',
            'client.px-cloud.net', 'js.px-cloud.net', 'ift.px-cloud.net',
            'fst-ec.perimeterx.net', 'collector-a.perimeterx.net',
            'collector-a.px-cloud.net', 'ipinfo.io', 'client.wra-api.net', 'crcldu.com',
            'npm-assets.fiverrcdn.com', 'ri.px-cloud.net', 'dvp.px-cloud.net', 'fst-ec.px-cloud.net'))
        # Still host by host: no whole PerimeterX zone on a Fiverr lease.
        for zone in ('perimeterx.net', 'px-cloud.net', 'px-client.net'):
            self.assertNotIn(zone, fiverr.proxy_domains)

    def test_cookie_scope_preserves_current_known_resource_mapping(self):
        for policy in (upwork, fiverr):
            for host in policy.domains:
                with self.subTest(host=host):
                    self.assertEqual(policy.cookie_scope('https://'+host+'/account?x=1'),
                                     ('.'+policy.name+'.com', '/'))

    def test_cookie_scope_refuses_cross_resource_and_invalid_targets(self):
        for policy in (upwork, fiverr):
            for value in (None, 'http://'+policy.name+'.com/',
                          'https://'+policy.name+'.com.evil.example/',
                          'https://sub.'+policy.name+'.com/',
                          'https://user:pass@'+policy.name+'.com/',
                          'https://'+policy.name+'.com:444/', 'https://other.example/'):
                with self.subTest(policy=policy.name, value=value):
                    with self.assertRaises(ValueError):
                        policy.cookie_scope(value)
        with self.assertRaises(ValueError):
            upwork.cookie_scope('https://fiverr.com/')

    def test_upwork_known_browser_challenge_signals(self):
        for body in ('<title>Challenge - Upwork</title>',
                     '<title>Just a moment...</title>', '<title>Just a moment…</title>',
                     '<form id="challenge-form"></form>',
                     '<div id="challenge-running"></div>',
                     '<div id="cf-challenge-running"></div>',
                     "<div id='captcha-container'></div>"):
            with self.subTest(body=body):
                self.assertEqual(upwork.classify(200, {}, body), 'challenge')
        self.assertEqual(upwork.classify(403, {'CF-Mitigated': 'challenge'}, ''), 'challenge')

    def test_upwork_confirmed_hard_block_precedes_paid_challenge(self):
        body = ('<title>Attention required! | Cloudflare</title>'
                '<div id="cf-error-details">You have been blocked</div>')
        self.assertEqual(upwork.classify(403, {'cf-mitigated': 'challenge'}, body), 'blocked')
        for status, text in ((200, body), (403, '<title>Attention required! | Cloudflare</title>'),
                             (403, '<div id="cf-error-details">You have been blocked</div>')):
            with self.subTest(status=status, text=text):
                self.assertIsNone(upwork.classify(status, {}, text))
        self.assertEqual(upwork.classify(403, {}, '<title>Access denied</title>'), 'blocked')

    def test_upwork_ip_country_block_is_a_block_not_a_paid_challenge(self):
        # Synthetic hard-block response shape; no captured scripts, styles or identifiers.
        body = (FIXTURES / 'upwork-blocked-synthetic.html').read_text(encoding='utf-8')
        self.assertEqual(upwork.classify(403, {}, body), 'blocked')
        # Even if Cloudflare also marks it: nothing there for a solver.
        self.assertEqual(upwork.classify(403, {'cf-mitigated': 'challenge'}, body), 'blocked')
        self.assertEqual(classify_challenge('https://www.upwork.com/freelance-jobs/video-editing/', 403, {}, body),
                         'blocked')
        # A real challenge stays a challenge.
        self.assertEqual(upwork.classify(403, {'cf-mitigated': 'challenge'}, '<title>Just a moment...</title>'),
                         'challenge')

    def test_fiverr_retained_perimeterx_and_page_challenge_signals(self):
        for body in ('<div id="px-captcha"></div>', "<div id='px-captcha'></div>",
                     '<div id="captcha-container"></div>',
                     '<form id="challenge-form"></form>',
                     '<title>Verify you are human</title>',
                     '<title>Just a moment</title>'):
            with self.subTest(body=body):
                self.assertEqual(fiverr.classify(200, {}, body), 'challenge')
        self.assertEqual(fiverr.classify(403, {'CF-Mitigated': 'challenge'}, ''), 'challenge')

    def test_fiverr_plain_access_denied_does_not_approve_or_trigger_px_solve(self):
        body = '<title>Access denied - Fiverr</title>'
        self.assertEqual(fiverr.classify(403, {}, body), 'blocked')
        response = SimpleNamespace(status_code=403, headers={}, text=body)
        def must_not_run(value):
            raise AssertionError('A generic denial cannot become an accepted resource')
        self.assertEqual(fiverr.check_response(response, must_not_run),
                         {'accepted': False, 'reason': 'blocked'})
        self.assertEqual(fiverr.classify(403, {}, body+'<div id="px-captcha"></div>'), 'challenge')

    def test_fiverr_visible_challenge_text_requires_missing_server_payload(self):
        for body in ('<h1>Press &amp; hold</h1>', '<p>Complete the task</p>',
                     '<h2>It needs a human touch</h2>'):
            with self.subTest(body=body):
                self.assertEqual(fiverr.classify(200, {}, body), 'challenge')
                rendered = '<script id="perseus-initial-props">{}</script>'+body
                self.assertIsNone(fiverr.classify(200, {}, rendered))
        rendered = '<script id="perseus-initial-props">{}</script><div id="px-captcha"></div>'
        self.assertEqual(fiverr.classify(200, {}, rendered), 'challenge')

    def test_reference_text_scripts_and_comments_do_not_establish_challenge(self):
        body = ('<title>Help with CAPTCHA</title><main>CAPTCHA documentation</main>'
                '<script>const task="complete the task"; const id="px-captcha";</script>'
                '<!-- <div id="px-captcha">Press & hold</div> -->')
        self.assertIsNone(upwork.classify(200, {}, body))
        self.assertIsNone(fiverr.classify(200, {}, body))

    def test_plain_http_errors_are_not_guessed_as_captcha(self):
        for policy in (upwork, fiverr):
            for status in (401, 403, 429, 500):
                with self.subTest(policy=policy.name, status=status):
                    self.assertIsNone(policy.classify(status, {}, '<h1>Request failed</h1>'))

    def test_check_response_rejects_known_challenge_before_positive_callback(self):
        def must_not_run(response):
            raise AssertionError('Operation callback must not approve a challenge page')
        for policy, body, state in (
                (upwork, '<title>Challenge - Upwork</title>', 'challenge'),
                (upwork, '<title>Access denied</title>', 'blocked'),
                (fiverr, '<div id="px-captcha"></div>', 'challenge')):
            with self.subTest(policy=policy.name, state=state):
                response = SimpleNamespace(status_code=200, headers={}, text=body)
                self.assertEqual(policy.check_response(response, must_not_run),
                                 {'accepted': False, 'reason': state})

    def test_positive_acceptance_callback_keeps_exact_operation_result(self):
        response = SimpleNamespace(status_code=200, headers={}, text='<main>Expected payload</main>')
        expected = {'accepted': True, 'expires_at': 2000, 'operation': 'specific-contract'}
        for policy in (upwork, fiverr):
            seen = []
            def accept(actual):
                seen.append(actual)
                return expected
            self.assertIs(policy.check_response(response, accept), expected)
            self.assertEqual(seen, [response])
            self.assertIs(policy.check_response(response, lambda value: False), False)

    def test_default_common_and_upwork_scan_keep_the_existing_prefix_limit(self):
        from request_gateway.session_manager.resources._common import signals
        text = 'a'*(2*1024*1024)+'<div id="px-captcha"></div>'
        for value in (text, text.encode()):
            with self.subTest(kind=type(value).__name__):
                self.assertNotIn('px-captcha', signals(value).ids)
                self.assertIsNone(upwork.classify(200, {}, value))
                self.assertIn('px-captcha', signals(value, limit=None).ids)

    def test_public_detector_uses_specific_policy_for_known_resource(self):
        body = '<h1>It needs a human touch</h1>'
        self.assertEqual(classify_challenge('https://www.fiverr.com/example', 200, {}, body), 'challenge')
        self.assertIsNone(classify_challenge('https://www.upwork.com/example', 200, {}, body))
        self.assertIsNone(classify_challenge('https://fiverr.com.evil.example', 200, {}, body))

    def test_public_detector_preserves_generic_structural_signals_without_site_guess(self):
        target = 'https://freelancehunt.com/projects'
        self.assertIsNone(get_resource_policy(target))
        for body in ('<title>Challenge - Upwork</title>',
                     '<title>Just a moment...</title>', '<title>Just a moment…</title>',
                     '<div id="px-captcha"></div>', '<div id="captcha-container"></div>',
                     '<form id="challenge-form"></form>', '<div id="challenge-running"></div>'):
            with self.subTest(body=body):
                self.assertEqual(classify_challenge(target, 200, {}, body), 'challenge')
        self.assertEqual(classify_challenge(target, 403, {'CF-Mitigated': 'challenge'}, ''), 'challenge')
        for status in (200, 403, 429):
            self.assertIsNone(classify_challenge(target, status, {}, '<h1>Request failed</h1>'))
        self.assertIsNone(classify_challenge(target, 403, {}, '<title>Access denied</title>'))
        self.assertIsNone(classify_challenge(target, 200, {}, '<h1>It needs a human touch</h1>'))

    def test_public_detector_keeps_confirmed_generic_hard_block_separate(self):
        body = ('<title>Attention required! | Cloudflare</title>'
                '<div id="cf-error-details">You have been blocked</div>')
        self.assertEqual(classify_challenge('other.example', 403,
                         {'cf-mitigated': 'challenge'}, body), 'blocked')
        self.assertIsNone(classify_challenge('other.example', 200, {}, body))

    def test_cold_policy_lookup_does_not_import_solver_or_credentials(self):
        script = (
            'import sys; from request_gateway.session_manager.resources import classify_challenge, get_resource_policy; '
            'assert get_resource_policy("upwork").challenge_type == "cloudflare"; '
            'assert get_resource_policy("fiverr").challenge_type == "perimeterx"; '
            'assert classify_challenge("other.example", 403, {"cf-mitigated":"challenge"}, "") == "challenge"; '
            'assert "request_gateway.human_emulator.solvers" not in sys.modules; '
            'assert "request_gateway.human_emulator.credentials" not in sys.modules; '
            'assert "curl_cffi" not in sys.modules'
        )
        result = subprocess.run([sys.executable, '-B', '-c', script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
