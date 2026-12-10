"""Helpers every layer uses, one copy each.

``shared`` sits below every other package and imports none of them: the gateway, the
session manager, the route provider, the human emulator, the checkers and the pinggy
service may all import it (``ALLOWED`` in ``conventions.py``). It knows no site, route
or solver. Each image that runs code importing it copies its modules.

- ``http_proxy``: an HTTP proxy request (head, Basic credentials, destination) and the
  refusal, with the realm the tunnel's health check expects.
- ``http_json``: JSON over HTTP to the services' own APIs, and their error answers.
- ``http_retry``: the seconds a ``Retry-After`` asks for.
- ``env``: settings from environment variables, and ports.
- ``jsonlog``: one JSON object per line on stdout.
- ``files``: an atomic write and a non-blocking OS file lock.
- ``domains``: a domain normalised, and whether a host is under a domain.
- ``aio``: an await that cancellation cannot abandon, and SIGTERM.
"""
