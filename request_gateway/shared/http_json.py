"""JSON over HTTP between this project's own services, and their error answers.

The services' APIs answer JSON: the route provider (``vpn_hub/client.py``), the pinggy
service (``pinggy/client.py``) and the providers' pushes (``providers/supervisor.py``).
Their clients go straight to the service: proxy variables in the environment are
ignored. An error answer is ``{"error": code}``; a 503 also says ``Retry-After: 5``.

aiohttp is imported only by ``error_response``: provider images without it use the
clients here.
"""
import json
import urllib.request


def opener():
    """A urllib opener that ignores the environment's proxy variables."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(opener, method, url, payload=None, *, timeout):
    """Send ``payload`` as JSON (none: no body) and read the JSON answer.

    An error status raises ``urllib.error.HTTPError``; ``error_code`` reads its code."""
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, method=method, headers={'Content-Type': 'application/json'})
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


def error_code(error):
    """The ``error`` an HTTP error answer names, or None when it names none; closes it."""
    try:
        return json.loads(error.read(16384)).get('error')
    except (OSError, ValueError, AttributeError):
        return None
    finally:
        error.close()


def error_response(code, status):
    """An API's error answer: ``{"error": code}``; a 503 asks to retry in 5 s."""
    from aiohttp import web
    headers = {'Retry-After': '5'} if status == 503 else None
    return web.json_response({'error': code}, status=status, headers=headers)
