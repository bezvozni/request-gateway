# VPN Hub

The Hub is the core of the route provider. Providers send it their routes; it checks each
route's exit IP, ping and speed, lists the healthy ones, and hands them out to anyone who
asks, through one HTTP API and one HTTP proxy. Clients use it only through that API
(D-128): the Hub's state lives nowhere else. It holds nothing for a client, runs no
provider process and knows no sites (D-155).

Use it over HTTP, or from Python with
`from request_gateway.route_provider.vpn_hub.client import VPNHubClient`. The gateway's
session manager uses the same Hub and adds site and CAPTCHA state on top.

## Files

- `server.py`: `VPNHub`, built from the parts below; holds their shared state and runs them
  (`run`); `main` is the entry. `Provider`, `VPNHubError` and the route constants are
  importable from here too.
- `routes.py`: the route table. Takes the providers' lists, lists the healthy routes, and
  hands them out round robin (`next_route`).
- `health.py`: the checks: exit IP, ping, speed; manual check jobs.
- `check_store.py`: writes the check results to `state/checks.json`.
- `proxy.py`: the HTTP proxy that carries a client's connection on a route.
- `api.py`: the HTTP API, and the self-repair of its listener.
- `route_stream.py`: the route list as a stream. `follow.py`: `RouteFollower`, a
  client's copy of the list kept up to date from that stream.
- `lifetimes.py`: how long each service's routes live.
- `telemetry.py`: the Hub's metrics for the shared telemetry (D-156).
- `speed.py`: the bounded bandwidth probe.
- `loop_watch.py`: records what blocks the event loop. `storage_io.py`: writes off the
  event loop. `runtime.py`: the lock that allows one Hub per state folder.
- `client.py`: the Python client and a CLI.
- `service_policy.py`: per-service settings from the config (`pin_discovery_exit`).

Shared with the providers and the solver's entry, one level up:
[`../network.py`](../network.py) (upstream connections, TLS, the exit-IP probe, the
public-destination check) and [`../providers/`](../providers/README.md).

## Using a route

```python
import requests
from request_gateway.route_provider.vpn_hub.client import VPNHubClient

client = VPNHubClient()
route = client.next(domains=('example.com',))
with requests.Session() as session:
    session.trust_env = False
    session.proxies = {scheme: route['proxy_url'] for scheme in ('http', 'https')}
    response = session.get('https://example.com', timeout=30)
    response.raise_for_status()
```

- **Getting one.** `POST /v1/routes/next` gives the next listed route of the chosen source.
  When every route has had its turn, the round starts again. `exclude` lists route ids,
  services or exit IPs the client does not want now. When nothing fits, the answer is an
  immediate `503 no_healthy_provider` with `Retry-After: 5`: there is no queue.
- **What it is.** A route is `{id, service, exit_ip, latency_ms, ends_at, proxy_url}`.
  `ends_at` is set only when the provider gives the route an end (a Tor circuit).
- **The proxy URL.** `proxy_url` is `http://<id>@127.0.0.1:<port>`: the user name picks
  the route; there is no password. The port is the one the host reaches the proxy on: in
  Docker the published `HUB_PROXY_PORT`, passed in as `VPN_HUB_PUBLISHED_PROXY_PORT`;
  otherwise `proxy_port`. A `VPNHubClient` that reaches the API at another host
  (`VPN_HUB_URL`) rewrites the URL to that host, and to `VPN_HUB_PROXY_PORT` if set (18888
  inside the Compose network). The Hub's own URL then stays in `host_proxy_url`.
- **Using it.** A client uses a route as long as it is listed (`GET /v1/routes/{id}`; 404
  means it is gone) with the same `exit_ip`. Nothing is renewed or released.
- **Following the list.** `client.watch()` (`GET /v1/routes/watch`) sends a `snapshot` of
  the whole list first, then the changes `added`, `changed`, `removed` and `ready`. After a
  broken connection it connects again and gets a new snapshot. `RouteFollower` keeps a copy
  from it.
- **When a route changes.** A confirmed exit-IP change, the route leaving its provider's
  list, or an end of the route closes its open connections. The pinggy service ends the
  solver's grants on it from the same stream. A check can still miss a failure
  between two checks.

## Provider intake

A provider sends its whole current list: `PUT /v1/providers/<name>/routes` with body
`{"routes": [...]}`. A route is `id` and `upstream`, and optionally `pool`, `exit_ip` (the
exit the provider already knows; the route is then pinned to it) and `ends_at`. The
provider's supervisor sends the list at once on a change and every 15 s; the Hub keeps
none of it on disk.

- A new route gets its first check at once, then is listed if healthy.
- A route missing from the new list is removed, and its connections close as on an
  exit-IP change. A route whose `upstream` or `exit_ip` changed is a new route under the
  same id: the old one's connections close, and the new one is checked before it is
  listed. A connection never moves to another upstream.
- A change that keeps the upstream and exit (`pool`, `ends_at`) applies in place; the
  connections stay. A route past its `ends_at` leaves the list by itself.
- A bad list is refused whole with `400`, and the previous routes stay. Bad means: not a
  list, an unknown field, a repeated id, an invalid id, `upstream`, `pool`, `exit_ip` or
  `ends_at`, or more than 1000 routes. An id another provider already sent is
  `409 route_id_taken`.
- A provider not heard from for 60 s (`provider_silence_seconds`) is forgotten with its
  routes (`provider_silent` in the log). For the first 30 s after a start
  (`provider_grace_seconds`), `ready` is `false`: the providers are still sending.
- Routes given in the Hub's own config (`providers`) are for tests and local runs; the
  stack config has none.

## API

The API listens on port 18889: on `127.0.0.1` by default, on `0.0.0.0` inside its container
(`VPN_HUB_HOST`, so the other containers reach it). It has no authentication and returns
route proxy URLs. What keeps it private is where it is published: compose publishes the API
and the proxy only on `BIND_IP`, which defaults to `127.0.0.1`. Never publish them on
`0.0.0.0` of a host that faces the internet; the solver's way in is the pinggy entry, which
asks for a grant. An error is `{"error": code}`; a 503 adds `Retry-After: 5`.

| Method | Path | Meaning |
|---|---|---|
| GET | `/v1/status` | Routes with IP, health, ping, speed, `listed`, open connections and the check in progress; the providers that send (`pushed`); traffic by service; the last check jobs; `lifetimes` per service; the provider catalog |
| PUT | `/v1/providers/<name>/routes` | A provider's whole list of routes |
| GET | `/v1/routes` | `{"ready", "routes"}`: the routes that carry traffic now, lowest ping first; `ready` once every route had its first check and the start grace is over |
| POST | `/v1/routes/next` | The next route: `exclude`, `domains`, optional `source` |
| GET | `/v1/routes/watch` | The list as Server-Sent Events: a snapshot, then changes |
| GET | `/v1/routes/{id}` | A listed route, or `404 unknown_route` |
| POST | `/v1/checks` | A manual check job: `provider` (a route id, a service or `all`), `bandwidth`, `download_bytes`, `upload_bytes`. `pages=true` is refused with `400 page_checks_not_here` |
| POST | `/v1/shutdown` | Stop the Hub |

`next` ignores keys it does not know, so older clients keep working; `external` meant a
grant for the solver, which is now the pinggy service's.

## Proxy

The proxy listens on port 18888, bound and published like the API (see above): it has no
password, so it must not be reachable from the internet. The route id is the user name; a
password, if sent, is ignored. An unknown id gets `407`; a known route that is not listed now (unhealthy,
removed) gets `503 route_unavailable`. Destinations must be public addresses on ports 80
and 443. A route that changes while its upstream connects is refused. Traffic is counted
by service. The request is read and refused the same way as in the solver's entry
(`request_gateway/shared/http_proxy.py`).

## Checks and speed

- **Routine checks.** Each route's exit IP is read through the route (`api.ipify.org` over
  TLS, 35 s limit); the time it takes is the route's ping. A healthy route is checked every
  `healthy_interval` seconds, an unhealthy one every `health_interval` (default 30, at
  least 5). The interval is the pause after that route's own check, not a cycle over the
  pool. At most `check_workers` checks run at once (default 8, at most 32).
- **First checks.** A new route's first check has its own slots of the same size, so a
  provider that sends many routes at once does not wait behind routine checks.
- **Automatic speed.** A short sample, 256 KiB down and 64 KiB up, runs on
  `speed_interval` (default 1800 s), after an error, and whenever the exit IP changed. It
  is skipped while the route carries client connections, once the route has a sample on
  its current exit. A failed sample does not make a route unhealthy.
- **Manual jobs.** `POST /v1/checks` or the CLI `check`. One job at a time
  (`409 check_already_running`). With `bandwidth`, samples run one after another: by
  default 2 MiB down and 256 KiB up; `download_bytes` from 64 KiB to 8 MiB, `upload_bytes`
  from 0 to 1 MiB; at most 64 MiB per job.
- **What speed means.** The sample goes through the route to Cloudflare's speed endpoints
  (`speed.cloudflare.com`, method of github.com/cloudflare/speedtest). Mbit/s is the bytes
  actually received over the request's time, overhead included. It is a short probe of the
  path to Cloudflare, not a guaranteed bandwidth or a test of any site. Automatic and
  manual samples share the host's link, so a result reflects the load at that moment.
- `checking`, `check_stage`, `check_started_at` and `next_check_at` in `/v1/status` show
  what each route is doing now.

```bash
python -B -m request_gateway.route_provider.vpn_hub.client status
python -B -m request_gateway.route_provider.vpn_hub.client capacity
python -B -m request_gateway.route_provider.vpn_hub.client routes
python -B -m request_gateway.route_provider.vpn_hub.client watch
python -B -m request_gateway.route_provider.vpn_hub.client next
python -B -m request_gateway.route_provider.vpn_hub.client check --provider opera --bandwidth
python -B -m request_gateway.route_provider.vpn_hub.client stop
```

`capacity` reports coverage by provider without IPs: every catalogued provider, and
whether it is `sending` or `silent`. A silent provider's counts are unknown (`null`), not
zero.

## Short-lived routes first

If a service's routes do not live long, they are handed out first. Otherwise the
long-lived routes are used up while the short-lived ones disappear unused.

- The Hub measures how long each service's routes live (`lifetimes.py`). A route's life
  runs from the first list that has it to the first that does not, or that has it with
  another exit IP: then a client that follows the stream has lost it. It rides on the
  stream's comparison of the list, once a second.
- The last 20 lives per service are kept in memory. The median counts from three lives: one
  early loss says little. After a restart the count starts again.
- In a round of `next`, routes of services with a lower median go first, then services
  without a median; each group from the lowest ping. Each route still gets one turn per
  round. While no service has three lives, the order is by ping alone.
- The order is by service, not by each route's own end: a Tor circuit near its end does not
  go first, because the gateway needs time left on a route.
- `lifetimes` in `/v1/status`, and `lifetime` per service in `capacity`, give the median in
  seconds and the number of lives, without route ids or addresses.

## Configuration

The Hub reads a JSON config given by `--config`. The stack's config is
`docker/routes-stack.json` (in the image, `/var/lib/routes/stack-config.json`; `compose.yaml`
runs that one). A mistake in it takes down every route.

| Key | Default | Meaning |
|---|---|---|
| `proxy_port`, `api_port` | 18888, 18889 | Ports of the proxy and the API |
| `bind_host` | `127.0.0.1` | Address both listen on; `VPN_HUB_HOST` overrides it |
| `published_proxy_port` | none | The proxy port the host sees; `VPN_HUB_PUBLISHED_PROXY_PORT` overrides it |
| `allow_private_upstreams` | false | Allow upstreams on private addresses and single-label host names (provider containers); `VPN_HUB_ALLOW_PRIVATE_UPSTREAMS=1` also turns it on. Otherwise upstreams must be on loopback |
| `health_interval`, `healthy_interval` | 30, same as `health_interval` | Seconds between checks of an unhealthy and a healthy route; the stack uses 30 and 90 |
| `speed_interval` | 1800 | Seconds between automatic speed samples |
| `check_workers` | 8 | Checks at once, 1 to 32 |
| `checks_save_interval` | 15 | Seconds between writes of routine check results |
| `provider_silence_seconds`, `provider_grace_seconds` | 60, 30 | When a silent provider is forgotten; how long `ready` waits after a start |
| `services.<service>.pin_discovery_exit` | true | Keep a route on the exit its provider found (see Rules) |
| `providers` | `[]` | Routes given in the config, for tests and local runs |
| `page_checks` | | Not read. If enabled, the Hub logs `page_checks_ignored` |

Client side: `VPN_HUB_URL` (default `http://127.0.0.1:18889`; `http://routes:18889` from the
gateway's container) and `VPN_HUB_PROXY_PORT`.

## State and files

The state folder is `state/` next to the config file (in Docker, the `route-state`
volume). It is never committed.

- `checks.json`: each route's exit IP, ping, speed and health. Routine results are coalesced
  and written at most once per `checks_save_interval`; a manual job writes at once. Writes
  happen off the event loop, through a temporary file. At start the Hub reads back only the
  speeds of config-given routes: the routes providers send are not kept.
- `hub.lock`: one Hub per state folder; a second one exits with `hub_already_running`.
- `process.json`: the running Hub's pid and start time.
- `loop-stalls.log` (and one rotated `.1`): when the event loop stalls for more than 5 s, a
  watchdog thread writes every thread's stack once, and later how long the stall lasted.
- `api-listener-error.json`: the last error while reopening the API listener.

## Rules

- **Nothing is held.** No leases, renewals, releases, maintenance mode or idempotent
  handout receipts. So there is nothing to drain or restore on a restart: a deploy replaces
  the Hub under a running gateway, open connections close, and the routes come back with
  the same ids and IPs once checked.
- **A route never changes its exit under a client.** A confirmed IP change, a removed
  route or a stopped Hub closes the route's connections; a connection never moves to
  another IP. Do not carry cookies from one route to another without a check of your own.
- **No direct exit.** There is no fallback past the providers: every connection goes
  through a route's upstream, and the exit-IP probe accepts only a public address.
  Destinations must be public addresses on ports 80 and 443.
- **The realm is protocol.** A 407 names the realm `VPN Hub`; the pinggy tunnel's health
  probe depends on it. The string lives once, in `shared/http_proxy.py`, and `check.py`
  checks it. Do not rename it.
- **Rotating providers are not pinned (D-122).** A service whose exit changes on every
  reconnect (`exit_ip_behavior: rotates_on_reconnect` in its `provider.json`, today Psiphon)
  needs `"pin_discovery_exit": false` in `services`, or the Hub rejects its working routes:
  a pinned route fails its check on another exit. Unpinned, an IP change still closes the
  route's connections. `check.py` checks this.
- **The Hub runs no provider process.** Each provider's container keeps its clients
  (`providers/supervisor.py`) and finds new exits with its adapter (`providers/finding.py`).
  A route that fails its checks stays in the table as unhealthy and is not handed out until
  it passes again.
- **Tor is a provider, not part of the Hub (D-124).** Do not build Tor into the Hub, not
  even as temporary routes.
- **No site checks (D-155).** The Hub does not load pages or call solvers. A new route
  is checked on each site by the gateway before the site's sessions get it (D-142); a
  direct client of the Hub gets routes without site checks. That first check is the only
  paid check of a route (D-142): repeated paid checks were dropped, so do not add a periodic
  page or CAPTCHA check here; the Hub's own checks cost nothing.
- **Different IPs per site are the session manager's job** (D-038, D-154). `exclude` lets a
  client skip routes, services or IPs without the Hub knowing why (D-118).
- **Telemetry goes to the shared collector (D-156).** In the stack the Hub runs under
  `opentelemetry-instrument` as `vpn-hub`: its routes by provider are metrics
  (`telemetry.py`), its API's requests are spans, its events are logs. Without the
  collector it runs the same. State can also be read through the API: `/v1/status`,
  `/v1/routes` and the stream. Events go to stdout as JSON lines too.

## Resilience

- **API listener.** Every 5 s the Hub checks that the API server still accepts, and opens a
  new listener if not. The proxy and its open connections are untouched.
- **TLS context.** The default TLS context (`ssl.create_default_context`) is built once, in
  a worker thread, before the API and the proxy open; every probe reuses it. On Windows,
  loading the trust store can hold the GIL even from a worker, so it must not repeat on
  every probe. Certificate checks and host names stay verified. Changes to the system's
  certificates take effect at the next start.
- **Check results** are written by one worker owned by the Hub, outside the network loop;
  the next write carries the latest data, not a queue of old copies.

## Load on the event loop

The handout, the route stream and the proxy share one asyncio loop, so the loop's own work
was measured. `ci/bench_routes.py` repeats the measurement offline: N healthy routes of
three services, 20 lives per service. Medians in milliseconds, Python 3.11 on a
16-CPU Windows machine:

| Routes | `next` | Stream comparison (every second) | Saving checks (at most every 15 s) |
|---|---|---|---|
| 200 | 0.23 | 0.27 | 3.6 |
| 1,000 | 1.03 | 1.13 | 11 |
| 3,000 | 3.2 | 3.7 | 34 |

- There is no bottleneck even at 3,000 routes. The stream comparison takes under 0.4 % of
  the loop. Saving checks yields the loop after each route and writes the file in a thread.
- `next` takes each service's median life once per call, not once per route.
- The rest of `next` is selecting the source's routes and sorting by ping, O(N) per call. A
  cached order would add state to reset on every ping change; at these numbers it is not
  needed. Nor is SQLite for the check results: at 3,000 routes the file is about 560 KB
  and is written in tens of milliseconds outside the loop.

## Tests

```bash
python -X utf8 -B -m unittest discover -s tests/unit/route_provider/vpn_hub -t . -p "test_*.py"
python -X utf8 -B -m unittest discover -s tests/integration/route_provider/vpn_hub -t . -p "test_*.py"
```
