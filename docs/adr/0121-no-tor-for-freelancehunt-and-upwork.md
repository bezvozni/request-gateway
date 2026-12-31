# ADR-0121: No Tor for Freelancehunt and Upwork

- **Status:** Accepted
- **Date:** 2026-11-30
- **Decided by:** the maintainer
- **Cited as:** `D-121`

## Context

Tor has far more exit addresses than the VPN providers give, so it could add capacity. It was
tried only as a client: Tor's official Expert Bundle, its signature checked, configured never to
relay or exit traffic for others.

- Probe 1, without a solver: 30 isolated circuits gave 29 different exits. Freelancehunt answered
  `403` on 30 of 30 and Upwork on 30 of 30.
- Probe 2, through the solver: Freelancehunt answered "Attention Required! | Cloudflare" and
  Upwork "Blocked". These are blocks, not challenges: no CAPTCHA was offered, so nothing could be
  solved or paid for.

## Decision

Tor is not a source of routes for Freelancehunt or Upwork, neither alone nor with a solver.

Repeat the trial only on new grounds: a site stops blocking Tor, a new site that does not block
Tor needs routes, or a way to exit from addresses outside Tor's public list appears (bridges
change only the entry, not the exit). Start with the free probe, and go on to a paid one only
when pages come back unblocked.

## Alternatives

Tor with a solver behind it: the sites block Tor's exits outright, so there is nothing to solve.

## Consequences

- **Pros:** no traffic or money spent on exits these sites refuse.
- **Costs:** these sites rely on the VPN providers' exits alone.

## Amendments

- **2026-12-01** (ADR-0124): Tor serves Google Trends. This decision still holds for
  Freelancehunt and Upwork.
- **2026-12-07** (ADR-0153): the route provider chooses the source. Only Google destinations go
  to Tor first; every other destination gets a VPN route.
- **2026-12-31** (ADR-0157): the route provider moves to its own repository, which keeps a copy of
  this record and the tests of its side. Named below is what this repository guards.

## Verification

- `tests/integration/session_manager/test_route_follow.py` —
  `FirstChecksDueTests.test_a_tor_route_is_due_only_where_tor_serves`
