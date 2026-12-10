# ADR-0120: A solver service gets its own hosts, our User-Agent and the challenge page

- **Status:** Accepted
- **Date:** 2026-11-30
- **Decided by:** the maintainer
- **Cited as:** `D-120`

## Context

CapSolver, a paid service that solves Cloudflare's challenge, failed for two reasons once its key
was right:

- its browser first checks the proxy through Cloudflare's own sites, which the solve's grant did
  not allow, so the service answered `ERROR_PROXY_CONNECT_REFUSED`;
- the site then rejected most of the cookies it returned. A Cloudflare clearance cookie is bound
  to the browser that solved the challenge, and the service solved as a browser of its own.

## Decision

- A solver service lists the hosts its own browser visits in `service_proxy_domains`, and they
  join the solve's grant when that service is selected. CapSolver lists `cloudflare.com`.
- A service that accepts a User-Agent gets ours, `client_user_agent()`, the one the session's
  HTTP client sends. The cookie then works for the client that will use it.
- A service that accepts the challenge page gets it: CapSolver's `html` field. The site adapter
  passes the page along with its verdict (`challenge_html`).
- CapSolver becomes Freelancehunt's default service; Upwork keeps CaptchaAI.

The same record restored the name VPN Hub after a rename, and handed out routes to services in
proportion to their number of routes.

## Alternatives

None recorded.

## Consequences

- **Pros:** in the trials on Freelancehunt, the site accepted CapSolver's cookie 6 times of 6 with
  the page and our User-Agent, where it had accepted 1 of 5 without them. The same fields serve
  any later service.
- **Costs:** a solve's grant lets the service's browser reach a few hosts beyond the site.

## Amendments

- **2026-12-06:** when a site's solver service fails, the session manager falls back to the
  site's next service.
- **2026-12-07:** Freelancehunt solves with CaptchaAI by default, like Upwork. Both sites list
  CaptchaAI first and CapSolver second, so CapSolver solves for them only when CaptchaAI fails.
  The defaults are in `request_gateway/human_emulator/service-defaults.json` and in each site's
  `solvers` under `request_gateway/session_manager/resources/`.
- **2026-12-07** (ADR-0154): routes are handed out in a round from the lowest ping, not in
  proportion to a service's routes.
- **2026-12-09:** in each round, the routes of the services whose routes live shortest go first.

## Verification

- `tests/integration/human_emulator/test_capsolver.py` —
  `CapSolverTests.test_creates_one_task_and_polls_until_ready` (the task carries our User-Agent)
- `tests/unit/session_manager/test_resource_http.py` —
  `HTTPResourceTests.test_acceptance_checks_content_including_http200_challenge` (the challenge
  page travels with the adapter's verdict)
- `tests/integration/human_emulator/test_capzy.py` —
  `CapzySelectionTests.test_the_impulse_stays_default_and_capzy_is_explicit` (a service's own
  host, Capzy's geoip.capzy.ai, joins the grant)

Not covered by a test: CapSolver's cloudflare.com in a grant, and the `html` field in its task.
