"""Fiverr challenge type, PerimeterX signals and current cookie scope."""
from request_gateway.session_manager.resources import _common


name = 'fiverr'
domains = ('www.fiverr.com', 'fiverr.com')
challenge_type = 'perimeterx'
prepare_url = 'https://www.fiverr.com/categories/video-animation/video-editing?page=1'
# Observed in Fiverr's actual CAPTCHA HTML on 2026-11-23. Keep client/collector
# access specific instead of allowing all of perimeterx.net.
proxy_domains = ('px-cdn.net', 'client.perimeterx.net',
                 'collector-pxk3bezzfo.perimeterx.net',
                 # The solver's browser asked for these through the route and was
                 # refused on every recorded Fiverr solve of 30.11.2026
                 # (the refused destinations' log, 8 solves, 102 refusals).
                 'collector-pxk3bezzfo.px-cloud.net', 'collector-pxk3bezzfo.px-client.net',
                 'client.px-cloud.net', 'js.px-cloud.net', 'ift.px-cloud.net',
                 'fst-ec.perimeterx.net', 'collector-a.perimeterx.net',
                 # Still refused on the paid Tor trial of 30.11.2026 (4 solver calls, 0 passed):
                 # ipinfo.io on every solve, the others on some. Not known which of them
                 # the solver needs; all are single hosts reached through the route's exit.
                 'collector-a.px-cloud.net', 'ipinfo.io', 'client.wra-api.net', 'crcldu.com',
                 # Refused to Capzy's browser on all six solves of 01.12.2026; Fiverr
                 # accepted 2 of 6 cookies. The page's own scripts (8-18 requests a solve)
                 # and three more PerimeterX hosts.
                 'npm-assets.fiverrcdn.com', 'ri.px-cloud.net', 'dvp.px-cloud.net',
                 'fst-ec.px-cloud.net')
# Services that solve its challenge (human_emulator/perimeterx/<service>.py); the first is
# the default unless human_emulator/service-defaults.json names another.
solvers = ('the_impulse', 'capzy')


def classify(status, headers, text):
    page = _common.signals(text, limit=None)
    if (_common.mitigated(headers)
            or page.ids.intersection(('px-captcha', 'captcha-container',
                                      'challenge-running', 'challenge-form'))
            or page.title.startswith(('just a moment', 'verify you are human'))):
        return 'challenge'
    if page.title.startswith('access denied'):
        return 'blocked'
    if 'perseus-initial-props' not in page.script_ids and any(
            marker in page.visible_text for marker in
            ('press & hold', 'complete the task', 'it needs a human touch')):
        return 'challenge'
    return None


def cookie_scope(url):
    return _common.cookie_scope(url, domains)


def check_response(response, accept):
    return _common.check_response(response, accept, classify)
