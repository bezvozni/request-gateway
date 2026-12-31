# Session manager

The session manager issues **sessions**: a route (one exit IP for the session's whole life) plus the
cookies and User-Agent that opened a site on it. Before it issues a session it opens the site's
check page on the route and solves a CAPTCHA if one comes. Clients then report the responses they
get; the session manager classifies them and answers: carry on, here is a fresh solve, or here is
a new session on another route.

It runs in the gateway's process and serves the gateway's HTTP API on port 18890
(`request_gateway/server.py`; `127.0.0.1` by default, `REQUEST_GATEWAY_HOST`). The API has no
authentication; in compose only the `edge` service publishes it, on `BIND_IP` (default
`127.0.0.1`). Never publish it on `0.0.0.0` of a host that faces the internet. Layering:

```
gateway → session manager → route provider (routes), human emulator (CAPTCHA solver), checkers
```

The session manager may import the route provider, the human emulator, the checkers and `shared`;
none of those import it back (`ALLOWED` in `request_gateway/conventions.py`). The human emulator
knows no site: `solving.py` binds it to the sites in `resources/`.

## Files

| File | What it holds |
|---|---|
| `service.py` | `SessionService`: issue, client reports, re-solve, replace, heartbeat, reap |
| `route_choice.py` | `RouteChoice`: which route a new session of a site gets; whose fault a failure is |
| `solver_rotation.py` | `SolverRotation`: which CAPTCHA service a new session of a site gets |
| `route_watch.py` | `RouteWatch`: the route provider's list as the service follows it |
| `telemetry.py` | `SessionTelemetry`: sessions, challenges, solves and their cost for the shared telemetry (D-156) |
| `policy.py` | `decide`: what to do with a classified client response |
| `sites.py` | `SITES`, `Pacing`, `classify`, `within`, `SiteAdapter` |
| `handle.py` | `ResourceHandle`: one `ResourceSession` of a site URL on a route |
| `resource_session.py` | `ResourceSession`: readiness of a resource bound to one route and exit IP |
| `resource_http.py` | `HTTPResourceAdapter`: a curl_cffi Chrome context with caller-defined acceptance |
| `resources/<site>/` | per-site protection rules: domains, challenge type, signals, cookie scope |
| `solving.py` | `CATALOG` and `WORKFLOW`: the human emulator bound to the sites in `resources/` |
| `errors.py` | `SessionUnavailable` and `error_code` |

## Sessions

### Issue

`SessionService.create(site, domains=(), renewed=False)`:

1. Takes the next route from the route provider that the site may get (see Rules: one IP per
   site, routes kept out).
2. Opens the site's check page on it in a fresh curl_cffi Chrome context, solving a CAPTCHA if
   one comes (`handle.py`, `ResourceSession`).
3. Tries up to `issue_attempts` (3) routes. If none opens, it raises `SessionUnavailable` with
   the last failure's code. When the route provider has nothing to give, the code is the
   provider's own reason, such as `no_healthy_provider`, at once and without a queue.

The answer carries the session id, the route id and exit IP, the proxy URL as the host sees it
(`host_proxy_url`), the cookies and the User-Agent. Extra `domains` widen what the session may
be used for; each must be a plain host name (`invalid_domains` otherwise).

### Client reports

`SessionService.check(session_id, url=, status=, headers=, body=)` classifies a response the
client got (`sites.classify`) and applies `policy.decide`:

| Answer | When |
|---|---|
| `continue`, reason `clean` | no protection signal |
| `continue`, reason `solved` | a CAPTCHA after clean work, solved on the reported URL; fresh cookies and User-Agent come with the answer |
| `replaced` | the session is closed and a new one on another route is returned |
| `closed` | the session is closed and no new one could be issued now (`error`, `retryable`) |

The URL must be inside the session's domains (`url_outside_session`) and the status an integer
100–599 (`invalid_status`). Reports on one session run one at a time.

A re-solve on the client's URL is a new `ResourceSession` on the same route and the same context
as the session, so the solution's cookies land where the client's session lives.

### Lifetime

- A session has no TTL. It lives while its holder renews it: `heartbeat` (or a `check`)
  at least every `SESSION_HEARTBEAT_SECONDS` (15 s). Only the holder can say it is alive.
  A session with a `check` in progress is never closed for a missed beat.
- The gateway's own pool sessions have no heartbeat window: their holder is the gateway process.
- `reap` runs every second from the server loop. It closes sessions whose holder went silent,
  whose route ended (`ends_at`, which only a Tor circuit has), and whose route is gone from
  the provider's list or shows another exit IP.
- Sessions live in memory only. After a restart clients get `unknown_session` and ask for a new
  one.

## Rules

- **One IP per site (D-038, D-154).** A new session of a site never gets a route or an exit IP
  that another live session of that site has or is opening. The route provider gives routes to
  anyone and holds nothing, so the session manager keeps its own sessions apart.
- **A session never moves.** Its route and exit IP stay the same for its whole life. A
  replacement is always a new session with a new id. There is no direct connection to a site
  and no swapping of the route inside a session.
- **A CAPTCHA right after a vouch replaces the session.** The session manager vouches for a
  session when it issues it and after it re-solves. A CAPTCHA reported before the client got one
  clean page after such a vouch means the route is bad for the site right now: the session is
  replaced, not solved again (`challenged_right_after_vouch`). A CAPTCHA after clean work is
  solved on its URL, at most `max_resolves` (1) times per session.
- **A block is never solved.** It replaces the session. So does a challenge on a site without a
  solver (`challenge_unsolvable_site`).
- **Only a protection's own signals count.** Cloudflare, PerimeterX and Google's gates are
  read; what a site's page says is not. A bare 401 or 403 is the site's answer to that URL and
  goes to the client as a page. The check page the session manager opens itself must also answer
  2xx (`check_page_status`).
- **Routes at fault are kept out.** A failure the route is to blame for keeps the route out of
  the site's new sessions for `burn_seconds` (30 min). Failures that say nothing about the
  route do not: the session's time ran out, the grant or external entry failed, or the CAPTCHA
  service itself failed. A service's own word that the exit IP is banned or blacklisted
  (`ERROR_PROXY_BANNED`, `ip_blacklisted`) is the route's fault. The gateway's pacing
  rests a route for a site the same way.
- **One paid task per session.** A failed or unknown paid task is never sent again on the same
  session; an unknown outcome stays unknown in the solver's records (`SolverUnsettled` reaches
  the caller). No solution is carried over to another route.
- **New routes are checked before use (D-142).** A route the provider lists for the first
  time is opened on every site it serves before that site's sessions get it; a paid solve is
  allowed there. A site no client asks for pages is left out. See "First check of a new route" below.
- **No other paid check of a route (D-142).** Besides that first check, a route is tested only by
  the ordinary opening of the session it is issued for, and by checks that cost nothing (its exit
  IP, its listing). There are no repeated or scheduled paid checks: a solve is paid only to open
  or keep a session that is then used (a re-solve on a client's report belongs to its session),
  and the first check's session goes to the gateway's pool.

## CAPTCHA services per site

Clients never pick a solver: CAPTCHA is the session manager's business.

- A site's services come from the catalog: the default in `human_emulator/service-defaults.json`
  first, then the other services with an adapter for the site, in registration order
  (`solving.service_order`). Services without a key are used only when no service has one.
- After `solver_failures_to_switch` (2) service-side failures in a row on a site (the task was
  rejected or lost, the answer was not understood, the outcome is unknown, no slot), the
  service is set aside for that site for `solver_cooldown_seconds` (30 min) and new sessions
  take the next one. A solve clears the count. Answers about the proxy (banned, unreachable,
  blacklisted IP) and a session too short to submit do not count. Nor, today, does a missing
  key: `credentials.load` raises `SolverCredentialsUnavailable` while the site adapter prepares
  the solve, `ResourceSession` wraps it as `resource_adapter_managed_options_failed`, which is
  not a solver error, and `route_fault` counts that code against the route, so the route is
  kept out of the site instead of the service being set aside. If all are set aside, the one
  that comes back first is used.
- A service that refuses our account (`ERROR_ZERO_BALANCE`, `ERROR_NO_BALANCE`, a denied or
  unknown key) is set aside at its first such answer, and when all are set aside it is the
  last choice. It is tried again once the 30 minutes are over, so a topped-up balance is
  noticed without a restart.
- After 5 solutions in a row that the site did not take (`resource_solution_rejected`: the
  service delivered, and the page still was not accepted), the service is paused for that site
  for 30 min: no solve is paid for. New sessions take another service; with none left, a page
  opens only if no challenge comes. After the pause one more rejected solution pauses it again,
  and an accepted one ends the count. The log events `solution_rejected` (the check's reason and
  the HTTP status) and `solves_paused` say what happened.
- A session keeps its service for its whole life: a re-solve uses the service the session was
  prepared for.
- `GET /v1/solvers` shows each site's order, the current service, what is set aside and why;
  `GET /v1/sessions` shows each session's `solver`. Set-asides live in memory.

## Routes

- Routes come from the route provider (`VPNHubClient.next`). Which source fits a site (Tor first
  for Google, D-124) is the provider's choice by the session's domains, not this module's.
- The session manager follows the provider's route stream (`GET /v1/routes/watch`), started
  by the first session or the first look for new routes. While the stream is down it reads the
  list every `ROUTES_SECONDS` (5 s). An unreadable list closes nothing; nor does a route missing
  from a list that is not ready yet (the provider just started).
- `ResourceSession` checks before and after every step that its route is still listed with the
  same exit IP and proxy URL (`GET /v1/routes/{id}`).

### First check of a new route (D-142)

- `SessionService.first_checks_due()` names `(site, route)` pairs for routes the stream had never
  listed with that exit IP, once per site the route serves (`route_provider.sources.serves`; a Tor
  route serves Google only). What the provider lists before it first says it is ready is known,
  not new. A route not listed for `SEEN_SECONDS` (24 h) is forgotten.
- `Gateway.check_new_routes()` starts the checks every second; `Gateway.first_check()` waits for
  one of `FIRST_CHECK_WORKERS` (2) turns and for the site's and the IP's pacing, then calls
  `SessionService.open_on(site, route)`. When its turn comes and no client has asked the site
  for a page within `IDLE_SECONDS` (15 s), the check is skipped: the pool would close its session
  unused, and a solve paid for it would be lost. It is also skipped when the site's pool is full
  of sessions with a good solve (`SessionPool.stocked`).
- `open_on` opens a pool session of the site on exactly that route, under the same rules as any
  session (`route_taken` when the site refused the route lately or another of its sessions has
  the route or its IP). The check is the ordinary warm-up, so a solved session is not wasted: the
  gateway's pool takes it.
- A client that gets a route for a site before its first check there checks it with its own
  warm-up, so no route reaches a client unchecked for that site.
- Results: `first_checks` in `GET /v1/throughput`.

## ResourceSession

`ResourceSession` opens a resource on a route it is given (it never takes a route itself) and
returns a context only after the adapter accepted the target response. It is what each session
uses inside; it can also be used directly:

```python
from request_gateway import HTTPResourceAdapter, ResourceSession, VPNHubClient

def accepted(response):
    return response.status_code == 200 and response.json().get('resource') == 'example'

route = VPNHubClient().next(domains=('example.org',))
adapter = HTTPResourceAdapter('https://example.org/api/resource',
                              accept=accepted, acceptance_seconds=60)
session = ResourceSession('example', adapter=adapter, route=route)
await session.open_async()
try:
    http = session.context   # a curl_cffi session bound to the route's proxy
    # ... work on the same route here ...
finally:
    await session.close_async()
```

- **Operations.** `open_async` and `close_async`, one at a time per session
  (`resource_session_busy`). Cancellation waits for the current step and closes what it opened.
  `open_async` on an open session checks the target again without solving.
- **Checks.** Before and after every step: the route is still listed with the same exit IP and
  proxy URL, the context is bound to that proxy, and the observed IP is the route's. Then the
  adapter checks the target response. Errors carry codes such as `resource_route_gone`,
  `resource_route_changed`, `resource_proxy_changed`, `resource_ip_changed` and
  `resource_target_rejected`; adapter errors become `resource_adapter_<step>_failed`, without
  their text (it may hold cookies or signed URLs).
- **Time.** A session's window ends at the earliest of: `ttl_seconds` (a route without an end of
  its own), the route's `ends_at`, the acceptance (`acceptance_seconds`, or an `expires_at`
  the acceptance returns) and the solve. `remaining_seconds` is 0 until the target is accepted;
  the smaller of the monotonic and the wall-clock remainder counts, so turning the clock back does
  not extend a session. `status` gives `resource`, `ready`, `route`, `checked_at`, `expires_at`,
  `target_accepted`, `reason` and `remaining_seconds`.
- **Solving.** With `solve_challenges=True`, a target answer `accepted=False, reason='challenge'`
  for this resource leads to one paid solve through the human emulator's `ManagedSession` on the
  same route and context, with the session's grants (`grants=`, the pinggy client). After the
  solve the IP and the target are checked again; `ready` comes only after acceptance. The page
  (up to 1 MiB) is passed to solvers that accept it. `challenge_status` reports `started`,
  `attempted` (the task was submitted) and `solver_ready` (the service's normalised answer, not
  the target's acceptance).
- **Borrowed context.** A context passed in (a re-solve's) stays the caller's: closing the
  session leaves it open.

### Adapter protocol

An adapter has `target_url`, `domains`, a stable `identity` of its engine and profile, and:

| Method | Returns |
|---|---|
| `open_context(route)` | a new context bound to `route['proxy_url']` |
| `validate_context(context, route)` | `True` when HTTP and HTTPS go through the route's proxy |
| `observe_ip(context)` | the exit IP the context sees now |
| `validate(context, resource)` | `{accepted, resource, expires_at, reason}`, optionally `challenge_html` |
| `managed_options(context)` | keyword arguments for `ManagedSession` (`http=`, or the browser callbacks) |
| `snapshot(context)` | JSON-safe `{'state': {cookies, user_agent}, 'expires_at'}` |
| `close_context(context)` | — |
| `limit_remaining(context, seconds)` | optional: narrows the adapter's own request budget |

Callbacks may be sync or async: async ones are awaited on the caller's event loop, sync ones
run in a worker thread (`asyncio.to_thread`). `HTTPResourceAdapter`
requires an explicit acceptance callback that inspects the target content, and runs a known
resource's policy (`check_response`) before it.

## Sites

`sites.py` lists the sites the gateway issues sessions for:

| Site | Domains | Check page | Solver | Pacing |
|---|---|---|---|---|
| `fiverr` | `www.fiverr.com`, `fiverr.com`, `fiverr-res.cloudinary.com` (gig media) | a video-editing category page | PerimeterX (resource policy) | no spacing |
| `upwork` | `www.upwork.com`, `upwork.com` | a freelance-jobs page | Cloudflare (resource policy) | 15 s per IP, 1 s per site |
| `freelancehunt-api` | `api.freelancehunt.com` | one project of the public feed | none: the API shows no challenge | 5 s per IP, 1 s per site |
| `freelancehunt` | `freelancehunt.com` | the home page | Cloudflare, named in `sites.py` | 5 s per IP, 1 s per site |
| `trends` | `trends.google.com`, `google.com` | Trends for `geo=US` | none: a challenged route is replaced | no spacing |

A check page may redirect within its site's domains, for example to a language version: the
adapter follows up to 5 such redirects and reads the page they lead to, which must answer 2xx.
Freelancehunt's home page answers 307 behind its challenge (#38).

A URL belongs to the first site in this order whose domains cover its host, so
`api.freelancehunt.com` is `freelancehunt-api`, not `freelancehunt`.

The pacing values are the ones the collectors used for these sites; the gateway's pacer
(`request_gateway/pacing.py`) applies them. `sites.classify` reads Google's gates for Google hosts
(`checkers.challenges.google_gate`), else the resource policy or the generic signals
(`resources.classify_challenge`), then the Freelancehunt page check
(`checkers.challenges.page_challenge`).

`resources/<site>/__init__.py` holds what a protection needs per site: `domains`,
`challenge_type`, `prepare_url`, `proxy_domains` (hosts the solver's browser must reach, granted
for the solve), `solvers` (the services that solve it, the default first), `classify`,
`cookie_scope` and `check_response`. Upwork and Fiverr have resource policies;
Freelancehunt has only the solver entry.

- `get_resource_policy(target)` returns a known site's policy module, or None. It never loads keys
  or transports and does not guess a challenge type for an unknown site.
- `classify_challenge(target, status, headers, text)` returns `challenge`, `blocked` or None
  without choosing a solver or sending a task. Unknown targets get only the generic Cloudflare
  and PerimeterX signals.

## Configuration

The session manager reads no environment variable of its own. Its limits are constructor
arguments of `SessionService`, used with their defaults by `server.serve()`:

| Argument | Default | Meaning |
|---|---|---|
| `ttl_seconds` | 900 | bounds one opening or re-solve on a route without its own end |
| `burn_seconds` | 1800 | how long a route at fault is kept out of a site |
| `max_resolves` | 1 | re-solves per session |
| `issue_attempts` | 3 | routes tried per issue |
| `solver_failures_to_switch` | 2 | service-side failures in a row before a service is set aside |
| `solver_cooldown_seconds` | 1800 | how long a service is set aside |

Module constants: `SESSION_HEARTBEAT_SECONDS` (15), `ROUTES_SECONDS` (5), `SEEN_SECONDS` (24 h).

Through the clients it uses: `VPN_HUB_URL` and `VPN_HUB_PROXY_PORT` (route provider client),
`PINGGY_URL` (the solver's entry), and the solver keys (`<NAME>` or `<NAME>_FILE`, see
[the human emulator](../human_emulator/README.md)). `human_emulator/service-defaults.json` names
a site's default CAPTCHA service.

## State

Everything is in memory: sessions, routes kept out, set-aside services, and the routes seen for
first checks. Nothing is written to disk; a restart starts empty.

## Limits

- There is no solver for Google's CAPTCHA: a challenged `trends` session is replaced.
- Freelancehunt has no resource policy; its challenge type is named in `sites.py`.
- Acceptance beyond protection signals (is this the right content?) belongs to the client or to
  a site adapter its owner writes (D-042).
- `request_gateway/__init__.py` exports these classes lazily for the code and its tests; it is not
  a client API. Clients use the HTTP API ([README](../../README.md)), for example through
  `request_gateway.client.SessionClient`.
