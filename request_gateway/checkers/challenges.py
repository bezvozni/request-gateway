"""A protection's challenge or block in a site's answer, by the protection's own signals.

The session service reads every answer it opens a session with through these, after
the site's own policy in ``session_manager/resources``. What a site's pages say is
never read: only the markers of a CAPTCHA, a browser challenge or a gate.

- ``classify_page``: a page's CAPTCHA and browser-challenge markers, then its status;
- ``page_challenge``: a Freelancehunt page's challenge, by those markers;
- ``ChallengeHTML`` and ``google_gate``: Google's CAPTCHA, consent wall and
  "Sorry..." unusual-traffic block.

Checkers import no layer above them, so the caller reads the site's policy.
"""
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

CAPTCHA_PATTERNS = (
    r'<form\b[^>]*\bid\s*=\s*["\x27]captcha-form["\x27]',
    r'id\s*=\s*[\"\x27](?:px-captcha|captcha-container|captcha-box)[\"\x27]',
    r'please\s+(?:complete|solve)\s+(?:the\s+)?captcha',
    r'press\s+(?:and|&(?:amp;)?)\s+hold',
    r'<title[^>]*>[^<]*(?:captcha|verify (?:that )?you are (?:a )?human)',
)
CHALLENGE_PATTERNS = ('cf-chl-', 'challenge-platform', 'checking your browser', 'just a moment...')
# Cloudflare JavaScript Detections: a loader present on ordinary, already served
# pages (/cdn-cgi/challenge-platform/scripts/jsd/main.js). It is not a challenge.
# Counted as one, every real Freelancehunt page failed passability on 30.11.2026:
# 0 passed on 152 routes, with a solver called for each.
JS_DETECTIONS = re.compile(r'challenge-platform/(?:h/[a-z]/)?scripts/jsd/')

# Freelancehunt has no policy in session_manager/resources: its pages are read by markers.
FREELANCEHUNT_HOSTS = ('freelancehunt.com', 'www.freelancehunt.com')

# Google's "We're sorry..." page links this help article on unusual traffic.
UNUSUAL_TRAFFIC_HELP = 'support.google.com/websearch/answer/86640'


def classify_page(status, text, complete):
    """(result, captcha) of a page: its markers first, then its status and completeness."""
    text = text.lower()
    captcha = any(re.search(pattern, text) for pattern in CAPTCHA_PATTERNS)
    challenge_text = JS_DETECTIONS.sub('', text)
    challenge = any(marker in challenge_text for marker in CHALLENGE_PATTERNS)
    if captcha:
        return 'captcha', True
    if challenge:
        return 'browser_challenge', None
    if status == 429:
        return 'rate_limited', None
    if status in (401, 403):
        return 'blocked', None
    if status != 200:
        return 'http_error', None
    if not complete:
        return 'incomplete', None
    if '<html' not in text and '<!doctype html' not in text:
        return 'unexpected_page', None
    return 'page', False


def page_challenge(url, status, text):
    """'challenge' when a Freelancehunt page shows a CAPTCHA or a browser challenge, else None.

    A bare 401 or 403 is not a block: it may be the site's answer to this URL.
    """
    if urlsplit(url).hostname not in FREELANCEHUNT_HOSTS:
        return None
    result, captcha = classify_page(status, text, True)
    if captcha or result == 'browser_challenge':
        return 'challenge'
    return None


class ChallengeHTML(HTMLParser):
    """Google's gates in a page.

    ``challenge``: its CAPTCHA, a form or a reCAPTCHA widget. ``unusual_traffic``:
    its "Sorry..." page, which offers no CAPTCHA. Google serves it as a 403 or 429
    on any host, not only on ``/sorry/``. Only these signals of the gate are
    read, never what the site's own pages say.
    """

    def __init__(self):
        super().__init__()
        self.challenge = False
        self.unusual_traffic = False
        self._title = None

    def handle_starttag(self, tag, attrs):
        attrs = {name: value or '' for name, value in attrs}
        if tag == 'form' and (attrs.get('id') == 'captcha-form' or '/sorry/' in attrs.get('action', '')):
            self.challenge = True
        if tag in ('div', 'iframe') and 'g-recaptcha' in attrs.get('class', '').split() and attrs.get('data-sitekey'):
            self.challenge = True
        if tag == 'a' and UNUSUAL_TRAFFIC_HELP in attrs.get('href', ''):
            self.unusual_traffic = True
        if tag == 'title':
            self._title = ''

    def handle_data(self, data):
        if self._title is not None:
            self._title += data

    def handle_endtag(self, tag):
        if tag == 'title' and self._title is not None:
            if self._title.strip() == 'Sorry...':
                self.unusual_traffic = True
            self._title = None


def google_gate(url, status, body):
    """Google's own gates in an answer from a Google host: 'challenge', 'blocked' or None.

    The /sorry/ CAPTCHA is a challenge and the consent wall a block, by the URL. In a
    page, a CAPTCHA form or widget is a challenge, and the "Sorry..." unusual-traffic
    page a block when it comes as a 403 or 429. A bare 429 is not a gate: it is
    a rate limit like any site's.
    """
    parts = urlsplit(url)
    if parts.hostname == 'consent.google.com':
        return 'blocked'
    if parts.path.startswith('/sorry/'):
        return 'challenge'
    if not body.lstrip().startswith('<'):
        return None
    parser = ChallengeHTML()
    parser.feed(body)
    if parser.challenge:
        return 'challenge'
    if parser.unusual_traffic and status in (403, 429):
        return 'blocked'
    return None
