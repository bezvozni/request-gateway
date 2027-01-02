"""Gateway consumers use its HTTP client; route SDK remains independently importable."""
from importlib import import_module

__all__ = ('VPNHubClient',)


def __getattr__(name):
    if name != 'VPNHubClient':
        raise AttributeError(name)
    value = getattr(import_module('route_provider_client'), name)
    globals()[name] = value
    return value
