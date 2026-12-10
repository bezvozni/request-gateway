"""Per-service policies of the route provider, read from its config's ``services.<service>``.

  pin_discovery_exit   keep a route on the exit its provider found   [true]

The restart, memory and process knobs left with the managed clients: every
provider keeps its own clients in its own container. The reason for
``pin_discovery_exit`` and its measurements: D-122 and the docstring below.
"""


def policy_for(config, service):
    return config.get('services', {}).get(service, {})


def pinned_exit(config, provider):
    """The discovery IP a route must keep, unless its service rotates exits by design.

    Psiphon servers hand out a new egress IP on every reconnection: pinned to
    the discovery IP, 80 of 104 such routes failed as ConnectionError on
    30.11.2026 while their tunnels worked. With pin_discovery_exit=false an IP
    change still bumps the generation, so no connection ever switches IP."""
    if policy_for(config, provider.service).get('pin_discovery_exit', True) is False:
        return None
    return provider.config.get('discovery_exit_ip')
