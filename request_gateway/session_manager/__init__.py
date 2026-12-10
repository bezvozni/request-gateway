"""Session service: checked sessions by id, CAPTCHA detection and solving by the provider.

Collectors use ``request_gateway.client.SessionClient``; the service runs
as ``python -X utf8 -B -m request_gateway.server`` (127.0.0.1:18890).
Rules: ``policy.py``; sites: ``sites.py``; decision D-126.
"""
