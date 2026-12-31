# ADR-0142: A route gets a check that may cost money only before its first use

- **Status:** Accepted
- **Date:** 2026-12-07
- **Decided by:** the maintainer
- **Cited as:** `D-142`

## Context

Checking whether a route gets through a site's CAPTCHA can cost money: the check may have to pay
a solver. The question was how often to spend it.

## Decision

- **First check.** A route the route provider lists for the first time is opened on every site it
  serves before that site's sessions get it. A paid solve is allowed there, and the session it
  opens goes to the gateway's pool.
- **Before each issue.** Only the site the route is issued for is checked, by the ordinary opening
  of that session: a solve is paid only when the site shows a CAPTCHA, and the solved session goes
  to the client. Checking every site before each issue would pay for sites the client does not
  need.
- **The rest of the time,** only checks that cost nothing and cannot bring a CAPTCHA or a ban: the
  exit IP, liveness and latency, and passive numbers per site from real requests
  (`GET /v1/throughput`).
- There are no repeated or scheduled paid checks of a route. This replaces an earlier plan to
  recheck CAPTCHA now and then.

## Alternatives

- Check every site before each issue: pays for sites the client does not use.
- Recheck routes on a schedule: pays for checks whose sessions nobody uses.

## Consequences

- **Pros:** money is spent only on sessions that are then used, or on a route's first check.
- **Costs:** a route that goes bad for a site later is found by a client's session, not by a check.

## Amendments

- **2026-12-31** (#43): the first check is made only on sites clients ask for pages, now or
  within the last 15 seconds. Before, every new route was opened on every site it serves, also on
  sites whose collectors were stopped: the pool closed those sessions unused, and their solves
  were paid for nothing. A route not checked this way is checked by the opening of the first
  session it is issued for.
- **2026-12-31** (#45): the pool keeps a session with a paid solve for up to 15 idle minutes while
  the solve is under 30 minutes old, instead of 15 seconds, so a solve serves more pages. A first
  check is skipped while the site's pool is full of such sessions: one more would be paid for
  and not needed.

## Verification

- `tests/integration/test_gateway.py` — `FirstCheckTests`, `GatewayTests`
- `tests/integration/session_manager/test_route_follow.py` — `FirstChecksDueTests`
- `tests/integration/session_manager/test_sessions.py` — `OpenOnTests`

Not covered by a test: the absence of a periodic paid check. The route provider cannot run one,
since it imports no solver (`tests/integration/route_provider/test_boundary.py`).
