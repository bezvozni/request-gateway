# ADR-0160: A check the gateway cannot finish sets a route aside briefly

- **Status:** Accepted
- **Date:** 2027-01-01
- **Decided by:** the maintainer

## Context

A deploy that replaces the route provider and its provider containers leaves the provider
listing routes for a few minutes whose tunnels do not carry traffic yet. The gateway opens a
session on such a route, and its own check — the exit IP through `observe_ip`, or the page
through `validate` — fails with `resource_adapter_observe_ip_failed` or
`resource_adapter_validate_failed`. `route_fault` read that failure as the route's fault, so
the route was kept out of the site for the full `burn_seconds` (30 minutes). The routes recover
after about four minutes, so healthy routes stayed out of the sites for the remaining half hour.

## Decision

A check the gateway itself could not finish — the exit-IP or page check failed because the
provider's proxy was not carrying traffic, for example during a restart — says nothing about the
exit IP: the gateway's `check_failed` sets the route aside for `check_retry_seconds` (60 seconds),
not burned for `burn_seconds`, on both a first opening and a re-solve, and whether or not a solver
service is available. Only a failure that is the route's fault — the site rejected the exit IP, or
a solver service says the exit IP is banned — burns the route. A set-aside never shortens a burn
already set.

## Alternatives

- Burn every check failure for the full period: a restart removes healthy routes from the sites
  for half an hour.
- Set failed-check routes aside for nothing: one issue's retries keep taking the same route while
  other routes are free.

## Consequences

- **Pros:** a deploy that restarts the provider no longer keeps recovered routes out of the sites,
  and the next attempt of an issue takes another route.
- **Costs:** a route whose proxy is genuinely down for the site is tried again after a minute
  instead of being excluded for 30 minutes. The provider marks such a route down itself.

## Verification

- `tests/integration/session_manager/test_sessions.py` — `test_a_route_that_fails_its_check_is_set_aside_not_burned`, `test_a_resolve_that_fails_its_check_sets_the_route_aside_not_burned`, `test_a_set_aside_does_not_shorten_a_burn`, `test_a_check_that_fails_without_a_solver_still_sets_the_route_aside`, `test_without_a_solver_a_challenge_does_not_burn_the_route`
