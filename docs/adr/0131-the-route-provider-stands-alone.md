# ADR-0131: The route provider stands alone for clients that need only a route

- **Status:** Accepted
- **Date:** 2026-12-01
- **Decided by:** the maintainer
- **Cited as:** `D-131`

## Context

Some clients need only a route, a checked exit IP, and no page or session from the gateway: a
collector with a browser of its own, or a downloader. They should not need the gateway or the
session manager running to get one.

## Decision

- A client that needs only a route takes it from the VPN Hub's own HTTP API (`127.0.0.1:18889`)
  and uses it through the Hub's proxy (`127.0.0.1:18888`). Issuance, the exit-IP check, the hold
  on a site's domains and revocation work for it as for any other holder of a route. There is no
  second API and no extra process for the same thing.
- The Hub runs alone in a container, from an image of its own with the operator's configuration
  and its own state volume.
- The capacity report shows, per service, the routes it has and its unique healthy exit IPs; the
  totals count an exit shared by two services once. It promises nothing about any site.

## Alternatives

A separate service for direct clients: a second API for the same routes.

## Consequences

- **Pros:** anything that speaks HTTP can use a route; the route service can run without the
  rest of the stack.
- **Costs:** a direct client checks for itself whether a route works for its site.

## Amendments

- **2026-12-07** (ADR-0153): the Hub's API and proxy are the route provider's, one for every
  source, Tor included; its container is `routes`.
- **2026-12-07** (ADR-0154): nothing is leased. A client asks `POST /v1/routes/next` and gets a
  route with a `proxy_url` whose user name is the route id, with no password. A direct client
  gets routes without any site check, and it is not kept off the IPs the gateway's sessions use.
- **2026-12-08** (ADR-0155): page checks leave the route provider, and its code imports nothing
  from the layers above it, so its image carries none of them. Providers send it their routes.

## Verification

- `tests/integration/route_provider/vpn_hub/test_direct_routes.py` — `DirectRouteTests`
- `tests/integration/route_provider/test_boundary.py` — `BoundaryTests`
- `tests/container/routes_smoke.py` — the shipped `routes` image passes the route contract without
  network access
