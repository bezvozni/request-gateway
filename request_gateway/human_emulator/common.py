"""Helpers shared by the protection solutions in cloudflare/ and perimeterx/."""
from functools import lru_cache
import http.server
import threading


@lru_cache(maxsize=1)
def client_user_agent():
    """The User-Agent curl_cffi sends for impersonate='chrome' (our HTTP clients).

    cf_clearance is bound to the browser that solved it. A solver UA from another
    OS than our TLS/client hints (sec-ch-ua-platform) gets the challenge again:
    seen 29.11.2026, CapSolver Chrome/146 Windows vs our Chrome/146 macOS.
    Measured once over loopback, without network or proxies.
    """
    from curl_cffi import requests
    seen = {}

    class Echo(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen['ua'] = self.headers.get('User-Agent')
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(('127.0.0.1', 0), Echo)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with requests.Session(impersonate='chrome', trust_env=False) as probe:
            probe.get(f'http://127.0.0.1:{server.server_port}/', timeout=5)
    finally:
        server.shutdown()
        server.server_close()
    agent = seen.get('ua')
    if not isinstance(agent, str) or 'Chrome/' not in agent:
        raise RuntimeError('client_user_agent_unknown')
    return agent


def solution_cookies(solution, token_cookie):
    """All returned cookies by name: the cookies array, else the Cookie header, else the token."""
    cookies = solution.get('cookies')
    if isinstance(cookies, list):
        return {item.get('name'): item.get('value') for item in cookies
                if isinstance(item, dict) and item.get('name') and item.get('value')}
    header = solution.get('cookie')
    if isinstance(header, str) and '=' in header:
        pairs = (part.strip().partition('=') for part in header.split(';'))
        return {name: value for name, _, value in pairs if name and value}
    if isinstance(solution.get('token'), str) and solution['token']:
        return {token_cookie: solution['token']}
    return {}
