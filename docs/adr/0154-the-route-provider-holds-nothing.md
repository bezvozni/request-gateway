# ADR-0154: The route provider holds nothing; one IP per site is the session manager's rule

- **Status:** Accepted
- **Supersedes:** ADR-0038, and the issuance of routes by idempotency key
- **Date:** 2026-12-07
- **Decided by:** the maintainer
- **Cited as:** `D-154`

## Context

The route provider leased its routes: issuance by an idempotency key, renewals, revocation, a
database of leases, and the reservation of a site's exit IP (ADR-0038). That rule was made when
collectors took routes from the Hub themselves. Now the session manager opens every session of a
site and knows which IPs they hold, and direct clients only want a working route.

## Decision

- **The route provider holds nothing.** On a request it gives the next healthy route in a round,
  from the lowest ping, and skips what the client excludes (ADR-0118). The list is open. There
  are no leases, renewals, revocations or issuance records.
- **The proxy has no password.** The user name in the proxy URL only selects the route.
- **A route is checked by ping and exit IP.** The IP is checked because a session is bound to it,
  and a ping would not show a change of IP.
- **One IP per site is the session manager's rule.** A new session of a site never gets a route or
  an exit IP that another live session of that site has or is opening. When none is free, the
  gateway answers at once that there is none now. A session whose route went away or changed its
  exit IP is closed.
- **The solver's entry stays guarded.** It faces the internet, so it lets in only by a grant: a
  password and the session's domains, for one solve on one route. A grant is not a lease.

## Alternatives

- Keep leases and the IP rule in the route provider: more work for the service and for every
  direct client, for a rule only the session manager needs.
- Check routes by ping alone: a changed IP would go unseen.

## Consequences

- **Pros:** the route provider has no client state to keep, drain or restore; a deploy replaces it
  under a live gateway (ADR-0022).
- **Costs:** idempotent issuance, renewals and the restore of leases are gone, and so are Tor
  leases. Direct clients are no longer kept off the IPs the gateway's sessions use.

## Amendments

- **2026-12-08** (ADR-0155): the session manager follows the route list as a stream and closes a
  session at once when its route goes away or changes IP. The solver's entry moves to a
  container of its own, `pinggy`.
- **2026-12-09:** in each round, the routes of the services whose routes live shortest go first,
  so they are used before they end.

## Verification

- `tests/integration/session_manager/test_sessions.py` — `RouteTests`, `OpenOnTests`
- `tests/integration/route_provider/vpn_hub/test_hub.py` — `HubTests` (the handout and checks of
  routes)
- `tests/unit/route_provider/vpn_hub/test_exclude.py` — `ExcludeTests`
- `tests/integration/route_provider/vpn_hub/test_direct_routes.py` — `DirectRouteTests`
- `tests/integration/deployment/test_deploy.py` —
  `LiveRoutesIntegrationTests.test_a_route_given_before_deploy_carries_bytes_after_deploy_and_rollback`
  (nothing drained or restored across a deploy)
- `tests/unit/pinggy/test_grants.py` — `GrantsTests`
