__all__ = ["VPNHubClient"]


def __getattr__(name):
    if name in __all__:
        from request_gateway.route_provider.vpn_hub.client import VPNHubClient
        return VPNHubClient
    raise AttributeError(name)
