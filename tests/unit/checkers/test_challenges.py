"""A protection's challenge or block by its own signals: page markers and Google's gates.
D-158: response shapes use original synthetic publication fixtures.
"""
import unittest

from request_gateway.checkers.challenges import classify_page, google_gate, page_challenge

from tests.support import FIXTURES

GOOGLE_SORRY = (FIXTURES / 'google-unusual-traffic-synthetic.html').read_text(encoding='utf-8')
FH_URL = 'https://freelancehunt.com/project/demo/1.html'


class PageCheckTests(unittest.TestCase):
    def test_http_200_captcha_is_not_a_loaded_page(self):
        result, captcha = classify_page(200, '<html><div id="px-captcha"></div></html>', True)
        self.assertEqual(result, 'captcha')
        self.assertTrue(captcha)

    def test_generic_captcha_form_remains_a_challenge(self):
        html = '<html><form id="captcha-form"></form></html>'
        self.assertEqual(classify_page(200, html, True), ('captcha', True))

    def test_new_site_pages_and_browser_challenge(self):
        self.assertEqual(classify_page(200, '<html><title>Freelancehunt</title></html>', True), ('page', False))
        self.assertEqual(classify_page(403, '<html><title>Just a moment...</title>cf-chl-</html>', True),
                         ('browser_challenge', None))

    def test_browser_challenge_does_not_claim_visual_captcha(self):
        self.assertEqual(classify_page(403, '<html>challenge-platform</html>', True), ('browser_challenge', None))

    def test_cloudflare_js_detections_loader_on_a_served_page_is_not_a_challenge(self):
        # Shapes taken from saved Freelancehunt pages of 26.11.2026 (real page and challenge).
        for path in ('/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=a60952f63fb0bb09',
                     '/cdn-cgi/challenge-platform/h/b/scripts/jsd/main.js'):
            page = f"<html><title>Freelancehunt.com</title><script>var u='{path}'</script></html>"
            with self.subTest(path=path):
                self.assertEqual(classify_page(200, page, True), ('page', False))
        challenge = ("<html><title>Just a moment...</title><script>window._cf_chl_opt={};"
                     "a.src='/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1?ray=a6095bf26ffd0a69'"
                     "</script></html>")
        self.assertEqual(classify_page(403, challenge, True), ('browser_challenge', None))
        # The loader does not hide a real challenge script on the same page.
        both = ("<html><script>var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js';"
                "a.src='/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1'</script></html>")
        self.assertEqual(classify_page(200, both, True), ('browser_challenge', None))

    def test_plain_403_captcha_unknown_and_429_distinct(self):
        self.assertEqual(classify_page(403, 'Forbidden', True), ('blocked', None))
        self.assertEqual(classify_page(429, 'Rate limited', True), ('rate_limited', None))

    def test_truncated_or_wrong_body_not_success(self):
        self.assertEqual(classify_page(200, '<html>upwork</html>', False)[0], 'incomplete')
        self.assertEqual(classify_page(200, 'plain text', True)[0], 'unexpected_page')

    def test_normal_captcha_script_mention_not_challenge(self):
        result = classify_page(200, '<html>upwork privacy recaptcha integration</html>', True)
        self.assertEqual(result, ('page', False))


class PageChallengeTests(unittest.TestCase):
    def test_a_freelancehunt_captcha_or_browser_challenge_is_a_challenge(self):
        for url in (FH_URL, 'https://www.freelancehunt.com/'):
            for status, body in ((403, '<html><title>Just a moment...</title>cf-chl-</html>'),
                                 (200, '<html><div id="px-captcha"></div></html>')):
                with self.subTest(url=url, status=status):
                    self.assertEqual(page_challenge(url, status, body), 'challenge')

    def test_a_bare_status_or_a_page_is_no_challenge(self):
        # A bare 401 or 403 may be the site's answer to this URL, not a block.
        for status, body in ((403, 'Forbidden'), (401, ''), (429, 'Too Many Requests'),
                             (200, '<html><title>Freelancehunt</title></html>')):
            with self.subTest(status=status):
                self.assertIsNone(page_challenge(FH_URL, status, body))

    def test_only_freelancehunt_pages_are_read_by_markers(self):
        challenge = '<html><title>Just a moment...</title>cf-chl-</html>'
        for url in ('https://example.com/', 'https://api.freelancehunt.com/v2/projects',
                    'https://freelancehunt.com.evil.example/'):
            with self.subTest(url=url):
                self.assertIsNone(page_challenge(url, 403, challenge))


class GoogleGateTests(unittest.TestCase):
    def test_the_sorry_path_is_a_challenge_and_consent_a_block_by_the_url(self):
        self.assertEqual(google_gate('https://www.google.com/sorry/index?continue=x', 429, ''), 'challenge')
        self.assertEqual(google_gate('https://consent.google.com/ml?continue=x', 200, ''), 'blocked')

    def test_a_captcha_form_or_widget_is_a_challenge_whatever_the_status(self):
        for body in ('<form id="captcha-form"></form>', '<form action="/sorry/index"></form>',
                     '<div class="g-recaptcha" data-sitekey="fixture"></div>'):
            for status in (200, 429):
                with self.subTest(body=body, status=status):
                    self.assertEqual(google_gate('https://trends.google.com/trends/', status, body), 'challenge')

    def test_the_sorry_page_is_a_block_only_on_an_error(self):
        url = 'https://suggestqueries.google.com/complete/search?client=firefox&q=x'
        for status in (403, 429):
            with self.subTest(status=status):
                self.assertEqual(google_gate(url, status, GOOGLE_SORRY), 'blocked')
        self.assertIsNone(google_gate(url, 200, GOOGLE_SORRY))

    def test_a_mention_of_a_captcha_is_not_a_gate(self):
        # Script mentions alone are not challenge evidence. A concrete widget or form is.
        for body in ('<html>g-recaptcha data-sitekey integration</html>', '<div class="g-recaptcha"></div>',
                     'limited', ''):
            with self.subTest(body=body):
                self.assertIsNone(google_gate('https://trends.google.com/trends/api/explore', 429, body))


if __name__ == '__main__':
    unittest.main()
