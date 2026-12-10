# ADR-0155: The route provider only gathers and shows; providers send it their routes

- **Status:** Accepted
- **Date:** 2026-12-08
- **Decided by:** the maintainer
- **Cited as:** `D-155`

## Context

The route provider found exits for some providers itself and read files written by others: two
systems in one. The session manager read the route list every 5 s, so a session could keep
working for up to 5 s on a route whose IP had changed. The solver's tunnel lived in the route
provider, though the solver is not its client. And Tor was again set apart from the VPN
providers.

## Decision

- **A provider is a container with its adapter.** Finding and keeping exits is the adapter's only
  job. Opera, Psiphon and hide.me find their exits in their own containers.
- **Tor is an ordinary provider.** Its container keeps a stock of circuits, checks their exits,
  replaces those near their end and sends the list, like the VPN providers.
- **Providers send, the route provider gathers.** `PUT /v1/providers/{name}/routes` takes a
  provider's whole current list, at once on a change and every 15 s. A route missing from the
  latest list is removed and its connections close.
- **The route provider** gathers, checks ping and exit IP, lists and proxies. Nothing else: no
  page checks, and it knows no sites.
- **The list is a stream.** `GET /v1/routes/watch` (Server-Sent Events) sends the whole list, then
  each change. The session manager follows it and closes a session on a route that went away or
  changed IP at once; while the stream is down, it reads the list every 5 s.
- **The solver's entry is its own container, `pinggy`.** It gives grants at the session manager's
  request: a user name and password in the proxy URL, for one route and the session's domains,
  for 30 to 1800 s. A grant may be for any route, Tor's included; whether a site's solver may use
  Tor is the site's rule (ADR-0124).
- **The choice of source stays with the route provider** (ADR-0153).

## Alternatives

- WebSocket for the stream: a two-way channel is not needed.
- A registry such as etcd or Consul: the route provider already holds the table, since it checks
  and proxies the routes; a registry would only copy it.
- Providers keep writing files: an API is wanted.
- The choice of source in the session manager: it would undo ADR-0153 and leave direct clients
  without a choice.

## Consequences

- **Pros:** knowledge of each provider lives in one place, its adapter; a session stops on a
  changed route at once.
- **Costs:** after a restart of the route provider its table is empty until the providers send
  again. One more container and deploy step (`pinggy`). The route provider no longer restarts a
  provider's client: a live but unhealthy client's routes are simply not handed out until they
  pass their checks.

## Verification

- `tests/integration/route_provider/vpn_hub/test_provider_push.py` — `ProviderPushTests`
- `tests/integration/route_provider/vpn_hub/test_route_stream.py` — `RouteStreamTests`,
  `HubStreamTests`
- `tests/integration/session_manager/test_route_follow.py` — `RouteFollowerTests`,
  `FollowingServiceTests` (the session manager follows the stream)
- `tests/integration/route_provider/test_boundary.py` — `BoundaryTests`
- `tests/integration/pinggy/test_entry.py` — `EntryTests`
- `request_gateway/conventions.py` — the layer rule, run by `check.py --quick`
