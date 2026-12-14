"""One JSON object per line on stdout: how the services log (CONTRIBUTING.md).

A line names its component and event, ``{"hub": "listening", ...}``; the providers'
supervisor writes ``{"provider": ..., "event": ...}``. A line never carries a secret.

An ``event`` also goes to ``logging``: one INFO record, ``hub listening``, of the logger
``request_gateway.<component>``, with the fields as ``gateway.<component>.<field>``
(D-156). A process started by ``opentelemetry-instrument`` sends those records to the
shared telemetry as logs; without it nothing handles them and only stdout has the line.
"""
import json
import logging

LOGGER = logging.getLogger('request_gateway')
LOGGER.setLevel(logging.INFO)


def emit(record, *, ensure_ascii=True):
    """Print ``record`` as one JSON line and flush it."""
    print(json.dumps(record, ensure_ascii=ensure_ascii), flush=True)


def event(component, name, /, **fields):
    """``{component: name, **fields}`` as one line, such as ``{"hub": "listening"}``."""
    emit({component: name, **fields})
    LOGGER.getChild(component).info('%s %s', component, name, extra={
        f'gateway.{component}.{key}': value if isinstance(value, (bool, int, float, str)) else json.dumps(value)
        for key, value in fields.items() if value is not None})
