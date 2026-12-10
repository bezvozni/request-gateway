"""Small dependency-free HTML signals and unchanged cookie-scope validation."""
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit


@dataclass
class Signals:
    title: str
    ids: set
    script_ids: set
    visible_text: str
    raw: str


class _PageSignals(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids, self.script_ids = set(), set()
        self.title_parts, self.text_parts = [], []
        self.in_title = False
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        identity = dict(attrs).get('id')
        if identity is not None:
            self.ids.add(identity.lower())
            if tag == 'script':
                self.script_ids.add(identity.lower())
        if tag == 'title':
            self.in_title = True
        if tag in ('script', 'style'):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag == 'title':
            self.in_title = False
        if tag in ('script', 'style'):
            self.hidden = max(0, self.hidden-1)

    def handle_data(self, value):
        if self.in_title:
            self.title_parts.append(value)
        if not self.hidden:
            self.text_parts.append(value)


def signals(text, *, limit=2*1024*1024):
    """Read structural signals; None covers the full already-buffered response."""
    if isinstance(text, bytes):
        text = text[:limit].decode('utf-8', 'replace')
    if not isinstance(text, str):
        raise TypeError('resource_response_text_required')
    text = text[:limit]
    page = _PageSignals()
    page.feed(text)
    page.close()
    return Signals(' '.join(' '.join(page.title_parts).split()).lower(), page.ids,
                   page.script_ids, ' '.join(' '.join(page.text_parts).split()).lower(),
                   text.lower())


def mitigated(headers):
    return any(str(key).lower() == 'cf-mitigated' and str(value).lower() == 'challenge'
               for key, value in headers.items())


def hard_block(status, page):
    return (status == 403 and page.title == 'attention required! | cloudflare'
            and 'cf-error-details' in page.ids and 'you have been blocked' in page.raw)


def classify_generic(status, headers, text):
    page = signals(text)
    if hard_block(status, page):
        return 'blocked'
    if (mitigated(headers)
            or page.title in ('challenge - upwork', 'just a moment...', 'just a moment…')
            or page.ids.intersection(('px-captcha', 'captcha-container',
                                      'challenge-running', 'challenge-form'))):
        return 'challenge'
    return None


def cookie_scope(url, domains):
    try:
        target = urlsplit(url)
        valid = (target.scheme == 'https' and target.hostname in domains
                 and not target.username and not target.password
                 and target.port in (None, 443))
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise ValueError('resource_cookie_target_invalid')
    return '.'+target.hostname.removeprefix('www.'), '/'


def check_response(response, accept, classify):
    state = classify(response.status_code, response.headers, response.text)
    if state is not None:
        return {'accepted': False, 'reason': state}
    return accept(response)
