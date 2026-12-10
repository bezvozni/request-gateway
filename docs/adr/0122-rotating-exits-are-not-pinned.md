# ADR-0122: Routes of a service whose exit rotates are not pinned to their first IP

- **Status:** Accepted
- **Date:** 2026-11-30
- **Decided by:** the maintainer
- **Cited as:** `D-122`; also in Psiphon's `provider.json` (`exit_ip_evidence`)

## Context

The Hub pinned each route to the exit IP it saw when the route was found, and treated any other
exit as a failure. Psiphon's servers give a new exit IP on every reconnection. So most Psiphon
routes failed their checks while their tunnels worked: only 20 to 29 of about 120 were healthy,
and the failed ones were restarted in a loop.

## Decision

- Each service has a setting `pin_discovery_exit` in `services` of `docker/routes-stack.json`,
  `true` by default. A service whose exit rotates on reconnection gets `false`.
- Every provider declares how its exit behaves, `exit_ip_behavior` in its `provider.json`:
  `rotates_on_reconnect` (today Psiphon), `fixed_per_route` or `unverified`. `check.py` fails
  when a rotating service is still pinned.
- An unpinned route whose exit changes is still a new route for its clients: its open
  connections close, and a session never moves to the new IP. The exit-IP check before a route is
  handed out does not change.

## Alternatives

None recorded.

## Consequences

- **Pros:** Psiphon's healthy routes went from about 20 to 63 within half an hour.
- **Costs:** a rotating route's IP changes more often, and every change ends the sessions on it.

## Verification

- `request_gateway/check.py` — the guard on `exit_ip_behavior` and `pin_discovery_exit`
  (`check.py --quick`)
- `tests/integration/route_provider/vpn_hub/test_hub.py` —
  `test_rotating_service_keeps_health_after_exit_change`,
  `test_pinned_service_still_rejects_exit_change`, `test_changed_exit_closes_the_route_connections`

Not covered by a test: the guard in `request_gateway/check.py` itself (it runs on the real
configuration, and no test feeds it a broken one).
