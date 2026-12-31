# ADR-0118: Clients exclude routes without saying why

- **Status:** Accepted
- **Date:** 2026-11-29
- **Decided by:** the maintainer
- **Cited as:** `D-118`

## Context

A client often knows that some routes will not do for it: a site blocks a provider, a solver
cannot work through a service, or the client already holds an exit IP. The route service knows
no sites, so it cannot work this out itself, and it should not learn the reasons.

## Decision

A request for a route may name what to skip: `exclude` takes route ids, services and exit IPs.
The route service never gives an excluded route and does not know why it was excluded. A
collector, for one, skips the services its site blocks.

The same record also paced the restarts of two providers' clients (a longer pause, at most three
at a time, with jitter, and for one of them a memory threshold), and renamed the Hub's package to
the route provider.

## Alternatives

None recorded.

## Consequences

- **Pros:** one small parameter carries every client's reasons; the route service stays without
  sites.
- **Costs:** when everything is excluded, the client gets no route and has to wait.

## Amendments

- **2026-11-30** (ADR-0120): the rename is undone; the Hub keeps its name.
- **2026-12-01** (ADR-0126): the session service uses `exclude` to keep a route that failed a
  site out of that site's new sessions for 30 minutes.
- **2026-12-07** (ADR-0154): the session manager also uses `exclude` to keep a site's sessions on
  different IPs.
- **2026-12-08** (ADR-0155): the route provider runs no provider's client, so the pacing of their
  restarts left it; each provider's container restarts its own clients.
- **2026-12-31** (ADR-0157): the route provider moves to its own repository, which keeps a copy of
  this record and the tests of its side. Named below is what this repository guards.

## Verification

- `tests/integration/test_route_contract.py` — `GatewayOnTheContractTests` (what a client excludes is not given; the
  refusal is the provider's)
- `tests/integration/session_manager/test_sessions.py` — `RouteTests` (what the session manager
  excludes)
