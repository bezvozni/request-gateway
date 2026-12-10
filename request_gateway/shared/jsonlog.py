"""One JSON object per line on stdout: how the services log (no ``logging``, CONTRIBUTING.md).

A line names its component and event, ``{"hub": "listening", ...}``; the providers'
supervisor writes ``{"provider": ..., "event": ...}``. A line never carries a secret.
"""
import json


def emit(record, *, ensure_ascii=True):
    """Print ``record`` as one JSON line and flush it."""
    print(json.dumps(record, ensure_ascii=ensure_ascii), flush=True)


def event(component, name, /, **fields):
    """``{component: name, **fields}`` as one line, such as ``{"hub": "listening"}``."""
    emit({component: name, **fields})
