"""Upwork challenge type, response signals and current cookie scope."""
from request_gateway.session_manager.resources import _common


name = 'upwork'
domains = ('www.upwork.com', 'upwork.com')
challenge_type = 'cloudflare'
prepare_url = 'https://www.upwork.com/freelance-jobs/video-editing/'
# Cloudflare widgets load their script/frame outside the protected site.
# Authenticated live ingress also observed Upwork's asset and consent scripts.
proxy_domains = ('challenges.cloudflare.com', 'assets.static-upwork.com', 'transcend-cdn.com')
# Services that solve its challenge (human_emulator/cloudflare/<service>.py); the first is
# the default unless human_emulator/service-defaults.json names another.
solvers = ('captcha_ai', 'capsolver')


def classify(status, headers, text):
    page = _common.signals(text)
    if _common.hard_block(status, page):
        return 'blocked'
    # Upwork's own refusal of the exit IP ("Blocked - Upwork": "IP/country block",
    # seen on Tor exits) offers nothing to solve: a block, never a paid challenge.
    if page.title in ('access denied', 'blocked - upwork'):
        return 'blocked'
    if (_common.mitigated(headers)
            or page.title in ('challenge - upwork', 'just a moment...', 'just a moment…')
            or page.ids.intersection(('captcha-container', 'challenge-running',
                                      'challenge-form', 'cf-challenge-running'))):
        return 'challenge'
    return None


def cookie_scope(url):
    return _common.cookie_scope(url, domains)


def check_response(response, accept):
    return _common.check_response(response, accept, classify)
