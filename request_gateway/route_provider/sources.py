"""The route provider's sources and its choice among them (D-124, D-153, D-155).

Every provider sends its routes to the route provider; Tor is one of them. A source
is a group of providers: 'tor' is the routes of provider ``tor``, and 'vpn' every other
route. Which source fits which destination is the route provider's knowledge, from
D-124's probes: Google (Trends) works on Tor, so Tor goes first there and the VPN routes
take over when Tor has none; Fiverr, Upwork and Freelancehunt fail on Tor, so everything
else goes to VPN. A client may still name a source itself. The choice stays in the route
provider (D-155).
"""
from request_gateway.shared.domains import under_any

# Sources besides 'vpn', each the providers whose routes it has.
SOURCES = {'tor': ('tor',)}

# Destinations that go to Tor first (D-124); a subdomain counts as its domain.
TOR_FIRST = ('google.com',)


def source_order(domains):
    """Sources to try, in order, for a client that names the ``domains`` it will open.

    Its route serves all of them, so Tor goes first only when all of them suit it. A
    client that names no domains gets a VPN route."""
    if domains and all(under_any(domain, TOR_FIRST) for domain in domains):
        return ('tor', 'vpn')
    return ('vpn',)


def source_of(route):
    """The source of a listed route, by its ``service``: the one that names it, else 'vpn'."""
    return next((name for name, services in SOURCES.items() if route.get('service') in services), 'vpn')


def serves(route, domains):
    """Whether a client that names ``domains`` could get ``route``: its source is in their
    order. A new route is checked on the sites it serves."""
    return source_of(route) in source_order(domains)
