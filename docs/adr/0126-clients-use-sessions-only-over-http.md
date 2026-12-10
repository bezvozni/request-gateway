# ADR-0126: The session service is its own process, and clients use it only over HTTP

- **Status:** Accepted
- **Date:** 2026-12-01
- **Decided by:** the maintainer
- **Cited as:** `D-126`

## Context

The solver used to run inside each collector's process, as library code, once per route. A second
CAPTCHA on the same route was an error that made the collector start over. A fix to a solver took
effect only when every collector restarted, and what one collector learned about a bad route,
the others never knew.

## Decision

The session service is a process of its own, above the route service and the solvers, with a
local HTTP API on `127.0.0.1:18890`. Clients use only that API.

- **Issue.** The service opens the site's check page on a new route and solves a CAPTCHA if one
  is shown, then gives the client the session: its leased route (a proxy), cookies and
  User-Agent.
- **Recognition.** The client reports each answer it gets, and the service reads it with its own
  rules.
- **A CAPTCHA after clean work** is solved on the URL where it came, on the same route and in the
  same HTTP context, at most once per session.
- **Replacement.** A CAPTCHA right after an issue or a solve, a block, or a failed solve replaces
  the session: a new session with a new id on another route. That route is kept out of the site
  for 30 minutes. Failures that are not the route's fault do not count against it. A session's IP
  never changes.
- **SDK.** The client SDK is one file that imports nothing else from this package (today
  `request_gateway/client.py`); HTTP works without it.
- Sessions live in memory: after a restart, clients get `unknown_session` and ask for a new one.

## Alternatives

- Build it into the Hub: the Hub knows no sites, and the module layout of ADR-0124 keeps each
  module to its own job. The same reason holds today (ADR-0155).
- Keep it a library in each collector: solver fixes would still need every collector restarted,
  and bad routes would not be shared.

## Consequences

- **Pros:** one place solves, learns about routes and gets fixed.
- **Costs:** clients depend on a running service; its sessions end when it restarts.

## Amendments

- **2026-12-01** (ADR-0128): the session service moves into the one package,
  `request_gateway/`, and runs in a container; clients still use only its HTTP API.
- **2026-12-07** (ADR-0154): a session's route is not leased. The session manager takes the next
  route, skipping what it excludes, and the session ends when the route goes away or changes IP.

## Verification

- `tests/integration/session_manager/test_sessions.py` — `ServiceTests`, `ServerTests`,
  `ClientTests`
- `tests/integration/test_gateway.py` — `GatewayServerTests`, `ClientFetchTests`

Not covered by a test: that the SDK, `request_gateway/client.py`, imports nothing else from this
package.
