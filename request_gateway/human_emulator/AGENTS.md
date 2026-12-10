# human_emulator: notes for any agent

The CAPTCHA solvers of the gateway. The repository's rules are in [AGENTS.md](../../AGENTS.md);
the one check is `python -X utf8 -B request_gateway/check.py`. The module reference, with its
configuration, state and errors, is the [README](README.md) next to this file.

## Layout: protection × service; sites are entries in resources

```text
cloudflare/<service>.py   how a service solves Cloudflare: CaptchaAI, CapSolver (cf_clearance + UA)
perimeterx/<service>.py   how a service solves PerimeterX: Capzy, The Impulse (_px* + UA)
solvers/<service>.py      the service's API client only: submit, poll, error codes
tasks/base.py             the paid task: receipt before the POST, deadline, requests to the API
tasks/slots.py            slots: how many tasks of one service run at once
tasks/abandoned.py        an abandoned receipt is kept as an unknown outcome; the task is not resent
errors.py                 solver errors and PROVIDER_ERRORS, the vendor codes that may be reported
common.py                 helpers of the solutions: client_user_agent(), solution_cookies()
catalog.py                Catalog(sites): a solution plus a site entry is an adapter
service-defaults.json     the default service of a site: {"freelancehunt": "captcha_ai", "fiverr": "capzy"}
relationships.json        informational list of type / site / service, checked against catalog.py
workflow.py               Workflow(catalog, policy).create_solver(): adapter, key, grant domains
session.py                ManagedSession: one solve on the caller's route, with its workflow and grants
credentials.py            keys from the environment: <NAME> or <NAME>_FILE (never print or log a value)
```

There are no site folders. A site is an entry in `session_manager/resources/<site>/`:
`domains`, `challenge_type`, `proxy_domains` and `solvers` (the services that solve it; the first
is the default). The sites with a solver are `_SOLVED` in `session_manager/resources/__init__.py`.

The human emulator knows no site and imports nothing above itself, only `shared` (`ALLOWED`
in `conventions.py`). `session_manager/solving.py` gives it the sites:
`CATALOG = Catalog(solver_sites())`, `WORKFLOW = Workflow(CATALOG, get_resource_policy)`, and
exports `create_solver`, `session_domains`, `CaptchaAISolver` and `ImpulseSolver`. `ManagedSession`
gets `workflow` and `grants` (the pinggy client, which the gateway makes). Solver state is one
folder per service: `$REQUEST_GATEWAY_STATE_DIR/human_emulator/solvers/<service>/state`.

Today: Cloudflare for Upwork and Freelancehunt through CaptchaAI and CapSolver; PerimeterX for
Fiverr through The Impulse and Capzy. The defaults are in `service-defaults.json`.

## Adding a service or a site

1. `solvers/<service>.py`, after `solvers/capsolver.py`: only the service's protocol, its error
   codes in `submission_terminal_errors` and `task_terminal_errors`. A code that may be reported
   goes into `PROVIDER_ERRORS` (`errors.py`). If a code means "the exit IP is banned", add it to
   `_ROUTE_ERRORS` in `session_manager/route_choice.py`: the route is then kept out of the site
   (The Impulse's `ip_blacklisted`).
2. `<protection>/<service>.py`: a class `<Protection><Service>` with `_solve(url, proxy_url)`,
   added to `SOLUTIONS` in `catalog.py`. If the service's browser reaches its own hosts through
   the route, list them in `service_proxy_domains` (CapSolver: `cloudflare.com`, D-120).
3. A site: an entry in `session_manager/resources/<site>/` and its name in `_SOLVED`. A new service
   for a site goes at the end of its `solvers` unless it should become the default. A site's
   default changes only in `service-defaults.json`.
4. The key: the service and its variable names in `credentials.ENV_NAMES`, the variables in
   `compose.yaml` and a line in `.env.example`. The owner of the deployment puts the value in
   `.env` (`<NAME>=`). `<NAME>_FILE` works only if the file is visible inside the `gateway`
   container (a compose secret or a mount); today that service gets neither.
5. Tests: `tests/<unit|integration>/human_emulator/test_<service>.py` against a fake API, with no
   network and no money (see `tests/integration/human_emulator/test_capsolver.py`). Update
   `relationships.json`: `tests/unit/human_emulator/test_layout.py` checks it against the catalog.

## Invariants

- A task sent to a paid service is never resent blindly. An unknown outcome is kept as unknown
  and does not block new independent tasks (D-081).
- A solution is valid only on the route and exit IP where it was obtained. Never move it to
  another IP.
- A solution's cookies go with the User-Agent they are bound to. A service that accepts a
  User-Agent gets **ours** (`client_user_agent()`: CapSolver and Capzy, the `userAgent` field);
  CaptchaAI and The Impulse take none and return their own. Where the service accepts it, it also
  gets the challenge page (CapSolver: the `html` field, D-120): `cf_clearance` is bound to the
  browser that solved it, and the page makes Freelancehunt accept the cookie far more often.
- A solve's grant names the site's domains and the hosts of the protection and of the
  service (`session_domains`); the pinggy entry refuses and logs any other host.
- No quota of our own on the number or cost of solves; the services' limits and the slots
  (`tasks/slots.py`) apply.
- A live probe against a paid service costs money: run one only when the task asks for it, one
  task at a time.

## Check

`python -X utf8 -B -m unittest discover -s tests/unit/human_emulator -t . -p "test_*.py"`, then the same
for `tests/integration/human_emulator`.
A few timing tests can fail under heavy load: rerun the failed test alone and report both results.
