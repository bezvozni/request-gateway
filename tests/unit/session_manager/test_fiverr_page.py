"""A complete Fiverr page above 2 MiB is classified whole, as the gateway reads it.

The session service reads a page with no body limit of its own, and the Fiverr
policy scans all of it. The checkers' bounded adapter that also tested a 4 MiB
body budget here ran only in tests and was removed.

D-158: response shapes use original synthetic publication fixtures.
"""
import unittest

from request_gateway.session_manager.resources import fiverr
from request_gateway.session_manager.sites import classify

from tests.support import FIXTURES

MIB = 1024*1024


def category(size, tail=b''):
    """An original synthetic category page, padded with a comment to ``size`` bytes, then ``tail``."""
    fixture = FIXTURES/'fiverr-category-synthetic.html'
    raw = fixture.read_bytes()
    assert size >= len(raw)+len(tail)+7
    padding = b'<!--'+b' '*(size-len(raw)-len(tail)-7)+b'-->'
    return (raw+padding+tail).decode()


class FiverrPageTests(unittest.TestCase):
    def test_a_complete_category_page_is_a_page(self):
        for size in (3*MIB, 4*MIB):
            with self.subTest(size=size):
                self.assertIsNone(classify(fiverr.prepare_url, 200, {'Content-Type': 'text/html'}, category(size)))

    def test_a_late_structural_challenge_on_a_complete_category_is_a_challenge(self):
        for identity in ('px-captcha', 'captcha-container', 'challenge-running', 'challenge-form'):
            with self.subTest(identity=identity):
                body = category(3*MIB, f'<div id="{identity}"></div>'.encode())
                self.assertEqual(classify(fiverr.prepare_url, 200, {}, body), 'challenge')
                self.assertEqual(fiverr.classify(200, {}, body), 'challenge')

    def test_large_literal_widget_markup_does_not_become_a_challenge(self):
        tail = b'<script>const example = "<div id=px-captcha></div>";</script><!-- <div id=px-captcha></div> -->'
        self.assertIsNone(classify(fiverr.prepare_url, 200, {}, category(3*MIB, tail)))

    def test_large_unrecognized_http200_without_protection_is_a_page(self):
        # What the page says is the site's business: no protection, no verdict.
        body = '<html><main>Unknown</main>'+' '*(3*MIB)+'</html>'
        self.assertIsNone(classify(fiverr.prepare_url, 200, {}, body))


if __name__ == '__main__':
    unittest.main()
