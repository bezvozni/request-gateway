# Human emulator: CAPTCHA solvers

The human emulator solves a site's CAPTCHA through a paid service (CaptchaAI, CapSolver, Capzy,
The Impulse) on the route the caller already holds. It sends one task per solve, keeps a receipt
of every paid task, and hands back the cookies and the User-Agent the solution is bound to. It
knows no site of its own: the session manager gives it the sites (`session_manager/solving.py`),
and the pinggy service lets the service's browser into the route for one solve.
How the session manager uses it is in [the session manager's README](../session_manager/README.md).

## Layout

```text
human_emulator/
  cloudflare/<service>.py     how a service solves Cloudflare (CaptchaAI, CapSolver)
  perimeterx/<service>.py     how a service solves PerimeterX (Capzy, The Impulse)
  solvers/<service>.py        the service's API client: submit, poll, its error codes
  tasks/base.py               the paid task: receipt before the POST, deadline, requests
  tasks/slots.py              slots: how many tasks of one service run at once
  tasks/abandoned.py          keeps an abandoned receipt as an unknown outcome
  errors.py                   solver errors and PROVIDER_ERRORS
  common.py                   client_user_agent(), solution_cookies()
  catalog.py                  Catalog(sites): a solution plus a site entry is an adapter
  workflow.py                 Workflow(catalog, policy): choice, key, grant domains, cookie scope
  session.py                  ManagedSession: one solve on the caller's route
  credentials.py              keys from the environment
  service-defaults.json       the default service of a site
  relationships.json          informational list of type / site / service
```

A site is not a folder here. It is an entry in `session_manager/resources/<site>/` with `name`,
`domains`, `challenge_type`, `proxy_domains` and `solvers` (the services that solve it, in
order). `catalog.py` binds each entry to the solution for its protection. Solver state
is one folder per service, not per site.

## Interface

Clients of the gateway use its HTTP API; the Python names below are for the gateway's own code
and tests. `session_manager/solving.py` builds `CATALOG = Catalog(solver_sites())` and
`WORKFLOW = Workflow(CATALOG, get_resource_policy)` and exports the bound names: `create_solver`,
`session_domains`, `captcha_types`, `captcha_services`, `service_order`, `resource_for`, `bound`,
`CaptchaAISolver` and `ImpulseSolver`.

```python
from request_gateway.session_manager.solving import captcha_services, captcha_types, create_solver

captcha_types()                    # ('cloudflare', 'perimeterx')
captcha_services('cloudflare')     # ('captcha_ai', 'capsolver')
solver = create_solver('upwork', service='captcha_ai')    # reads the key; sends nothing
```

- `Catalog(sites)`: `captcha_types()`, `captcha_services(type)`, `service_order(site)` (the
  configured default first, then registration order), `select_solver(type, service, resource=)`.
- `Workflow(catalog, policy)`: `create_solver(target, challenge_type='auto', service='auto',
  allowed_domains=None, **options)` picks one adapter and loads its key; no task is sent.
  `session_domains(domains, ...)` names the domains of a grant; `cookie_scope(url)` says where
  the cookies go.
- A solver: `solve(url, proxy_url)` returns `{'cookies', 'user_agent', 'expires_in'}`. `url` must
  be HTTPS on one of the solver's domains; `proxy_url` is the grant's proxy with user and password.
  Options: `timeout` (seconds, at most 240, the default), `state_dir` (tests only), `session`.
- `ManagedSession`: see below.
- `solver_credentials_present()` (`workflow.py`): which services have a key configured. It reads
  no file and queries no account.

### Choosing a type and a service

- A configured domain has one CAPTCHA type, from its site entry. An explicit type that differs is
  refused with `challenge_type_conflict` before any key is read.
- A host no site owns needs an explicit `challenge_type` and `allowed_domains`. Only Cloudflare is
  solved for such a host, with CaptchaAI's generic protocol (`GENERIC_SOLVERS`). Without
  `allowed_domains` the call fails with `challenge_target_allowlist_required`. Google hosts are
  refused (`challenge_type_unsupported`): reCAPTCHA needs tokens, not cookies.
- Freelancehunt has a solver entry but no resource policy, so its type is given explicitly:
  `create_solver('https://freelancehunt.com/', challenge_type='cloudflare',
  allowed_domains=('freelancehunt.com',))`.
- `service='auto'` takes the site's default once. It is one choice, not a chain: a failure does not
  switch the service inside a session. A service without an adapter for the type is refused with
  `challenge_service_unsupported` before the key is read.
- Which service a new session of a site gets, and when a failing service is set aside, is the
  session manager's choice (`session_manager/solver_rotation.py`). The gateway shows it at
  `GET /v1/solvers`.

## Services

| Service | Protection | Call | Result | Slots | Submission window |
|---|---|---|---|---|---|
| CaptchaAI | Cloudflare | `in.php`, method `cloudflare_challenge`, the route proxy; after a 20 s wait, `res.php` every 5 s | `cf_clearance` and its User-Agent | 5 | 110 s |
| CapSolver | Cloudflare | `createTask` `AntiCloudflareTask` with our User-Agent and the challenge page (`html`) when known; `getTaskResult` every 2 s | `cf_clearance` and its User-Agent, 120 s | 4 | 62 s |
| Capzy | PerimeterX | CapSolver's protocol at `api.capzy.ai`, `AntiPerimeterXTask` with the proxy and our User-Agent | `_px*` cookies and their User-Agent, 60 s | 4 | 62 s |
| The Impulse | PerimeterX | `POST /api/v1/px/tasks` with the proxy and the site's name; long poll of the task, up to 35 s | cookies and their User-Agent | 4 | none |

Sites: Upwork and Freelancehunt (Cloudflare: CaptchaAI, then CapSolver) and Fiverr (PerimeterX:
The Impulse and Capzy). `service-defaults.json` makes CaptchaAI the default for Freelancehunt and
Capzy for Fiverr; Upwork takes the first of its `solvers`, CaptchaAI.

Some services reach their own hosts through the route, so those join the grant
(`service_proxy_domains`): CapSolver checks the proxy through `cloudflare.com` (D-120), Capzy
looks up its location at `geoip.capzy.ai`.

## Configuration

| Variable | Use |
|---|---|
| `CAPTCHAAI_API_KEY`, `CAPTCHA_AI_KEY` | CaptchaAI key, in this order |
| `CAPSOLVER_API_KEY` | CapSolver key |
| `CAPZY_API_KEY` | Capzy key |
| `THE_IMPULSE_API_KEY` | The Impulse key |
| `<NAME>_FILE` | a file holding the key `<NAME>`; the variable itself is read first |
| `REQUEST_GATEWAY_STATE_DIR` | the state root; solver state goes under `human_emulator/solvers/<service>/state` |

- Keys come only from the environment (`credentials.ENV_NAMES`). A key is read anew on every call
  and never cached. A key file must be UTF-8 and at most 64 KiB.
- Compose passes both `<NAME>` and `<NAME>_FILE` to the `gateway` service from the local `.env`.
  That service is read-only and mounts only its state volume, so a key file must be made visible
  inside the container (a compose secret or a mount) before `<NAME>_FILE` can work. Today a key
  goes into `.env` as `<NAME>=`.
- `service-defaults.json`: an optional default service per site. A missing or unreadable file,
  or an unknown service, keeps the registration order.
- `relationships.json` is informational, not configuration. It lists only implemented adapters;
  `tests/unit/human_emulator/test_layout.py` checks it against the catalog. A method a vendor
  advertises is not an integration until it has an adapter.
- Without `REQUEST_GATEWAY_STATE_DIR`, state goes to `solvers/<service>/state/` in the package
  (ignored by Git).

## State and files

Each service has one state folder; every client of a service must use the same folder.

| File | What |
|---|---|
| `parallel/slot-N.json` | the receipt of the task that holds slot N |
| `parallel/slot-N.lock`, `parallel/scheduler.lock` | OS locks of the slots |
| `parallel/slot-N-recovery-*.tmp` | a receipt whose write failed, kept as it may be the only record of a paid task |
| `unknown-outcomes/<slot>-<sha256>/original.json` | the exact bytes of an abandoned receipt; `provider_error` in it is the service's code, when it gave one |
| `unknown-outcomes/<slot>-<sha256>/record.json` | its audit: `outcome: unknown`, `automatic_original_retry: false`, `decision: D-081` |

A receipt holds the service, the status (`submitting`, `pending`, `terminal`), the task id, the
outcome, a listed provider error code, the attempt id and a hash of the service and key. It never
holds the key, a proxy URL or cookies.

## Rules

- **One paid submission per solve, never resent blindly.** The `submitting` receipt is written
  before the POST; if it cannot be written, the POST is not sent. A POST is never retried. A
  failed or unknown paid task is never sent again in the same session.
- **An unknown outcome stays unknown and blocks nothing** (D-081). When a slot is taken and its
  receipt is not terminal and not locked by a live owner, the receipt is saved under
  `unknown-outcomes/` and the slot is reused. The old task is not polled, resent or marked as
  failed, paid or ready. If the receipt cannot be saved, the slot is skipped.
- **A solution belongs to its route and exit IP.** `ManagedSession` checks the exit IP before and
  after the solve. A solution is never moved to another IP, and an old solution never goes to a
  new session.
- **The session uses the User-Agent the solution is bound to.** A clearance cookie is bound to
  the browser that solved it, so the session takes the solution's User-Agent with its cookies.
  CapSolver and Capzy accept ours: they get `client_user_agent()` (the one curl_cffi sends as
  Chrome), and CapSolver also gets the challenge page in its `html` field (D-120). CaptchaAI and
  The Impulse take no User-Agent: they solve with their own and return it.
- **The grant names every host the service's browser visits**: the site's domains, its
  protection's hosts and the service's own hosts (`session_domains`). The pinggy entry refuses any
  other host and logs it.
- **Retries stay inside the deadline.** A failed GET, or an HTTP 408, 429, 500, 502, 503 or 504
  to a GET, is retried after 5, 10, then 20 s. CaptchaAI and The Impulse wait for `Retry-After`
  if it is longer; CapSolver and Capzy ignore it. The deadline and the grant are not extended.
- **No server text in errors.** An error carries our own snake_case code. A vendor code is kept
  only if it is in `PROVIDER_ERRORS`.
- **No quota of our own** on the number or cost of solves. The services' limits and the local
  slots apply.

## Errors

| Error | Code | Meaning |
|---|---|---|
| `SolverError` | its message, e.g. `captchaai_task_rejected`, `solver_queue_timeout` | a known failure; `provider_error` may name a listed vendor code |
| `SolverUnsettled(SolverError)` | its message | the outcome is unknown; never replay its POST |
| `SolverAttemptUnresolved(SolverUnsettled)` | `solver_attempt_unresolved` | this attempt's POST was sent and no result came; `submission_attempted`, `independent_requests_allowed` are true, `automatic_original_retry` false; the message stays the client's original code |
| `SolverSubmissionWindowTooShort(SolverError)` | `solver_submission_window_too_short` | no POST: too little time is left for the first result request |
| `SolverCredentialsUnavailable(CredentialError)` | `solver_credentials_unavailable` | no usable key (missing, unreadable, empty, over 64 KiB or not UTF-8); raised before a solver exists, with no key, path or original exception |

- A slot that does not come free before the deadline gives `solver_queue_timeout`, and no task
  is sent.
- A POST answered with HTTP 400, 401, 402, 403, 422 or 429 is a rejected submission
  (`solver_submission_rejected`). CapSolver and Capzy report errors in the body instead.
- The Impulse's `ip_blacklisted` gives `impulse_ip_blacklisted` with that provider error: the exit
  IP is banned for the site, so the session manager keeps the route out of the site.
- A solver made with `session=` belongs to the caller and solves one call at a time; a second
  concurrent call gets `solver_custom_session_busy`. Otherwise every call has its own HTTP
  session, deadline, slot and attempt id.

## ManagedSession

`ManagedSession(solver=None, *, route, workflow, grants, target=None, challenge_type='auto',
http=None, domains=None, observe_ip=None, apply_solution=None, ttl_seconds=900,
max_remaining_seconds=None)` runs one solve on a route the caller holds.

- `route` is a route from the route provider (`id`, `proxy_url`, `exit_ip`, optional `ends_at`).
  The caller gives either `http`, an HTTP client on that route's proxy with `trust_env` off, or
  the browser callbacks `observe_ip()` and `apply_solution(url, result)`.
- `workflow` makes the solver when none is given and names the grant's domains and the cookies'
  scope. `grants` is any object with `grant(route_id, domains, seconds)` and `revoke(grant_id)`:
  the pinggy client, which the gateway makes.
- The session ends at the route's `ends_at`, else after `ttl_seconds`, and never after
  `max_remaining_seconds`. A solve needs the solver's timeout plus 80 s left, else
  `managed_session_too_short`.
- `solve_async(url)`: check the exit IP (through `http` at `api.ipify.org`, or `observe_ip`),
  take a grant for the time left (30 to 1800 s), solve once, revoke the grant, check the exit IP
  again, then apply the User-Agent and cookies (or call `apply_solution`, which must return
  `{'applied': True}`). The session then ends 10 s before the solution expires.
- One solve per session: a second gives `managed_solve_already_attempted`. Grant refusals from the
  pinggy service (`external_bridge_unavailable`, `unknown_route`, `routes_unavailable`) keep their
  code; any other gives `managed_grant_failed`.
- `close()` revokes the grant. The HTTP client and the route stay the caller's. Detecting a
  challenge and accepting the target's page are the caller's job.

## Limits

- Only the adapters in `catalog.py` are implemented: Cloudflare through CaptchaAI and CapSolver,
  PerimeterX through Capzy and The Impulse.
- The slot counts are local client limits, not confirmed vendor quotas. CaptchaAI's 5 matches the
  thread count its `getbalance` reported.
- The tests run against fake APIs, with no network and no money. They cover parallel solves,
  process crashes and restarts, and locks across processes. A real reboot or power loss has not
  been tested.
- The module starts and stops no other process.
