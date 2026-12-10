# Route provider

The route provider is the layer that hands out routes: checked exit IPs that clients send
their traffic through. It gathers every source of routes behind one HTTP API
(`127.0.0.1:18889`) and one HTTP proxy (`127.0.0.1:18888`): the VPN providers, Tor, and any
later source such as paid proxies. It knows nothing about sites or CAPTCHAs. Neither the API
nor the proxy asks for a password: compose publishes them only on `BIND_IP` (default
`127.0.0.1`), and they must never be published on a host's internet-facing address.

| Part | Where | What it does |
|---|---|---|
| Entry and source choice | `__main__.py`, `sources.py` | `python -m request_gateway.route_provider --config <file>` runs the Hub with its sources. The `routes` service in `compose.yaml` runs it. |
| VPN Hub | [`vpn_hub/`](vpn_hub/README.md) | Takes the routes providers send, checks them, lists them and hands them out; the API and the proxy (D-128). |
| Providers | [`providers/`](providers/README.md) | One container per provider: its clients, its adapter that finds routes, and `supervisor.py`, which sends the routes to the Hub. |
| Tor | [`tor/`](tor/README.md) | A provider like the others, with its own container. |
| Network helpers | `network.py` | HTTP CONNECT and SOCKS5 to an upstream, TLS, the exit-IP probe and the public-destination check. The Hub, the providers, Tor and the solver's entry (`request_gateway/pinggy/`) share it. |
| Paid proxies | none | Not connected. |

## How routes flow

1. Each provider's container sends its whole current list of routes:
   `PUT /v1/providers/<name>/routes`, at once on a change and every 15 s. The route
   provider keeps none of it on disk.
2. The Hub checks each new route's exit IP before it lists it, then keeps checking it.
3. A client asks for a route: `POST /v1/routes/next`. It gets the next listed route in a
   round. Routes of services whose routes live shortest come first, each group from the
   lowest ping. Nothing is leased: there is nothing to renew or release.
4. The client uses the route through its `proxy_url`. The user name is the route id; there
   is no password.
5. Clients that need to know when a route goes away follow the list as a stream:
   `GET /v1/routes/watch` sends the whole list, then its changes. The session manager
   and the solver's entry follow it.

## Sources

A source is a group of providers (`sources.py`): `tor` is the routes of provider `tor`,
`vpn` is every other route. The route provider chooses the source from the domains a client
says it will open (D-153, D-155):

- Google domains (`google.com` and its subdomains) go to Tor first, then to VPN when Tor has
  no route. A client that names several domains gets Tor first only if all of them are
  Google's.
- Every other destination, and a client that names no domains, gets a VPN route.
- A client may name a source itself: `"source": "tor"` or `"source": "vpn"`.

The reason for this split is in D-124: probes found Google Trends works on Tor, while
Fiverr, Upwork and Freelancehunt fail on it (see [tor/README.md](tor/README.md)). The
domains only choose the source; they do not limit where the route's traffic may go.

## Rules

- **It knows no sites (D-155).** Page checks and CAPTCHA checks are not the route
  provider's job. Its code imports nothing from the layers above it (`checkers`, the
  session manager, the solver, the gateway); only `request_gateway/shared/`.
  `tests/integration/route_provider/test_boundary.py` checks this, and also runs the
  handout, the proxy and the route intake without those modules. The gateway checks a
  new route on each site before the site's sessions get it (D-142). That is the
  only check of a route that may cost money (a CAPTCHA solve); there are no repeated
  paid checks (D-142).
- **Keeping a site's sessions on different IPs is the session manager's job** (D-038,
  D-154), not the route provider's.
- **Clients talk only to the route provider** (D-131 for direct clients). Tor's own port
  is not published on the host: only the route provider and the adapter in the `tor`
  container use it.

The HTTP contract, Docker setup and capacity report are described in the
[gateway README](../../README.md).
