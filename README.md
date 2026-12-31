# Request Gateway

[![Request gateway](https://github.com/bezvozni/request-gateway/actions/workflows/session-provider.yml/badge.svg)](https://github.com/bezvozni/request-gateway/actions/workflows/session-provider.yml)

A local HTTP service that fetches web pages for data collectors. A collector asks for
a URL; the gateway sends the request through a checked VPN or Tor exit, inside a
session with the site's cookies and a browser User-Agent, waits as long as the site
needs between requests, recognises CAPTCHA and anti-bot pages, has a paid service solve
a CAPTCHA when it can, and returns the site's answer.

```
collector -> request gateway -> session manager -> route provider (VPN providers, Tor)
                                                -> solver (paid CAPTCHA services)
```

The gateway knows nothing about what a site serves. It knows only how fast a site may be
asked and which protection pages (CAPTCHA, Cloudflare, PerimeterX, Google's gates) the
solver handles or the gateway must avoid. Parsing pages is the collector's job.

## Layers

All code is in the Python package `request_gateway/`.

| Layer | Where | What it does |
|---|---|---|
| Request gateway | `server.py`, `gateway.py`, `pool.py`, `pacing.py`, `telemetry.py`, `client.py` | The HTTP API on port `18890`. `GET /v1/fetch?url=` returns a page. Keeps a pool of sessions per site and the pauses between requests. `client.py` is a one-file SDK for collectors. |
| Session manager | `session_manager/` | A session is a route plus cookies and a User-Agent. Opens a site on a route, recognises and solves a CAPTCHA, replaces a session that was blocked. Per-site settings in `sites.py`, per-site rules in `resources/`. |
| Route provider | `route_provider/` | Routes: checked exit IPs from the VPN providers and Tor, behind one HTTP proxy (`18888`) and one API (`18889`). Knows nothing about sites. |
| VPN providers | `route_provider/providers/<name>/`, `route_provider/tor/` | One container per provider (Opera, Psiphon, hide.me, Proton, Cloudflare WARP, Tor). Each runs its clients and sends its list of routes to the route provider. |
| Solver | `human_emulator/` | Paid CAPTCHA services: CaptchaAI, CapSolver, Capzy, The Impulse. |
| Solver's entry | `pinggy/` | A Pinggy Pro tunnel that lets a solving service reach one route for one solve, by a short-lived grant (`18886`). |
| Checkers | `checkers/` | Throughput per site and route, and the classifiers that tell a protection page from the site's own answer. |
| Shared helpers | `shared/` | Proxy request parsing, JSON over HTTP, `Retry-After`, environment readers, JSON log lines, atomic files. |

Each layer imports only the layers below it; `check.py` enforces this (see
[CONTRIBUTING.md](CONTRIBUTING.md)).

## Containers

`compose.yaml` runs the whole stack. Only the ports in the last column are published,
and only on `127.0.0.1`. Each image is `IMAGE_REGISTRY/<image>`, by default
`ghcr.io/bezvozni/request-gateway/<image>`.

| Service | Image | Role | Host port |
|---|---|---|---|
| `opera` | `opera` | Opera's regional proxies and a pool of direct exits | — |
| `psiphon` | `psiphon` | Independent Psiphon clients | — |
| `hide-me` | `hide-me` | hide.me locations | — |
| `proton` | `proton` | Proton VPN over WireGuard (`wireproxy`), from your configs in `config/wireproxy/` | — |
| `warp` | `warp` | Cloudflare WARP (`usque`), from your registration in `config/warp/` | — |
| `tor` | `tor` | A Tor client that keeps a stock of circuits (`TOR_CIRCUITS`, default 6) | — |
| `routes` | `routes` | The route provider: checks every exit and hands out routes | `18888` (proxy), `18889` (API) |
| `pinggy` | `pinggy` | The solver's entry from the internet | `18886` (grants API) |
| `gateway` | `gateway` | The request gateway and the session manager in one process | — (the edge holds its port) |
| `edge` | `caddy`, pinned by digest | Forwards the gateway port to every running gateway container, so a new gateway replaces the old one without downtime | `18890` |

A provider with nothing to run starts and sends an empty list: Psiphon with
`PSIPHON_COUNT=0`, hide.me with `HIDE_ME_COUNTRIES=,`, Opera with `OPERA_REGIONS=,` and
`OPERA_DIRECT_ENABLED=0`, Proton and WARP without their configs. An empty value in `.env`
does not turn a provider off: compose then uses the default.

## Quick start

You need an x86-64 (amd64) host with Docker Engine 25 or later and the `docker compose`
plugin: several provider images download amd64-only binaries, and the gateway's health
check uses `start_interval`. Python 3.11 is needed only for `deploy.py`, the SDK and the
tests.

```bash
git clone https://github.com/bezvozni/request-gateway.git
cd request-gateway
cp .env.example .env                                # every setting has a working default
docker compose -p request-gateway up -d --build     # builds all images from source
curl -s http://127.0.0.1:18890/v1/health
```

`deploy.py` manages the compose project `request-gateway`; give your own compose
commands the same `-p request-gateway`, so both act on one stack.

Routes appear within a minute: the providers start their clients and send their routes,
and the route provider checks each exit before it hands it out
(`curl -s http://127.0.0.1:18889/v1/routes` shows `ready: true` when the first round of
checks is done). Then fetch a page:

```bash
curl -s "http://127.0.0.1:18890/v1/fetch?url=https://trends.google.com/trends/?geo=US"
```

Build the images yourself, as above: the images in the default registry
(`IMAGE_REGISTRY=ghcr.io/bezvozni/request-gateway`) may not be public, and then a pull is
denied. To pull prebuilt images instead, point `IMAGE_REGISTRY` and `RELEASE` in `.env` at
a registry you can read, for example one your own fork's CI publishes to (it pushes every
image to `ghcr.io/<owner>/<repository>/<image>` on each push to `main`), and run
`docker compose -p request-gateway pull`. Updates and rollbacks go through `deploy.py`:
see [DEPLOY.md](DEPLOY.md).

To solve CAPTCHAs, add an API key of at least one solving service and a Pinggy Pro token
to `.env` (see [Configuration](#configuration)). Without them the gateway still works: a
challenged session is replaced by a new one on another route.

## The gateway API (port 18890)

### Fetch a page

```
GET /v1/fetch?url=https://www.fiverr.com/categories/...[&key=my-key]
```

With request headers, use `POST` with a JSON body; the gateway still sends a GET to the
site:

```
POST /v1/fetch
{"url": "https://fiverr-res.cloudinary.com/...mp4", "key": "optional", "headers": {"Range": "bytes=0-1048575"}}
```

The site is chosen by the URL's domain. Supported sites (`session_manager/sites.py`):
`fiverr` (including its media on `fiverr-res.cloudinary.com`), `upwork`,
`freelancehunt`, `freelancehunt-api` (its public API, which needs no CAPTCHA) and `trends`
(Google Trends). A URL of any other site gets
`400 unknown_site`.

Every answer has exactly one `outcome`:

| `outcome` | HTTP | When | What the client does |
|---|---|---|---|
| `page` | 200 | The site answered. `status` is its code as is: 403, 404 and 5xx are pages too. | Parse the page; what the code means is the client's call. |
| `unavailable` | 503 | The gateway has nothing to send the request with right now: `shutting_down`, `gateway_unavailable`, `pool_busy`, `key_busy`, `route_resting`, `rate_limited`, `session_ended`, or no route (`no_healthy_provider` and other route-provider codes). | Wait (`retry_after` when given) and try again. The URL is not at fault. |
| `failed` | 400 | The request itself is wrong: `unknown_site`, `invalid_request`, `invalid_json`, `invalid_headers`, `header_not_allowed:<name>`. `retryable: false`. | Fix the request. |
| `failed` | 502 | `request_failed:<error>` (a network error on the route), `attempts_exhausted` (every attempt ended in a challenge, a block or a replaced session) or `response_too_large` (the site's body is over 50 MiB; `retryable: false`). | Retry the URL later; when `retryable` is false, the same request will fail again (fetch a large file in parts with `Range`). |

A page carries `status`, `url` (after redirects), `headers`, `text` (or `content_base64`
for binary bodies), `route`, `exit_ip`, `solved` and `replaced`. An error carries
`error`, `retryable`, `outcome`, and when the gateway knows them, `reason` (`challenge`,
`blocked` or `rate_limited`: why it dropped the last session) and `retry_after` (seconds).

**Headers.** Up to 32 headers, each value up to 4096 characters, no line breaks. Site
headers such as `Range`, `Accept`, `Referer` or `Authorization` pass as they are. The
headers a session sets itself cannot be replaced and get `400 header_not_allowed:<name>`:
`Cookie`, `User-Agent`, `Sec-CH-UA*`, `Accept-Encoding`, `Host`, `Proxy-*`, `Connection`
and the other connection headers, `Content-Length`, `Expect`. With `Range`, the gateway
asks for an uncompressed body, so the ranges and `Content-Range` refer to the file
itself.

**Sessions and keys.** The gateway keeps up to 8 sessions per site, each on its own exit
IP. A request goes out in a session's own HTTP context, and only GET is sent to sites. A
`key` keeps consecutive requests on one session (one IP, one cookie jar) for multi-step
scenarios. A pool session or a key with no request for 15 s is closed, and its IP is free
for the site's other sessions. A session whose CAPTCHA was solved stays for up to 15 minutes
without a request while the solve is under 30 minutes old, so the next page needs no new solve.

### Pacing

The gateway waits between requests itself; a client needs no pauses of its own. The
settings are per site (`Pacing` in `session_manager/sites.py`):

| Site | Between requests on one IP | Between requests to the site | Rest after a 429 | Growth |
|---|---|---|---|---|
| `upwork` | 15 s | 1 s | 120 s | doubles with each 429 in a row, up to 30 min |
| `freelancehunt`, `freelancehunt-api` | 5 s | 1 s | 30 min | — |
| `fiverr`, `trends` | — | — | 120 s | doubles, up to 30 min |

- A `Retry-After` (seconds or a date) is honoured, up to one hour.
- A rest applies to one exit IP on one host. An answer below 400 resets the count.
- A 429 never reaches the client. The gateway rests the IP and retries the same request
  from another IP, within 3 attempts; the page then has `replaced: true`. With no other
  IP, the client gets `503 rate_limited` with `retry_after`.
- Any code without a protection's signals (401, 403, 404, 5xx) is the site's answer: it
  goes to the client as a page, and the IP is not penalised.
- A CAPTCHA or block the gateway cannot pass replaces the session and keeps the route
  away from that site for 30 minutes.
- The gateway's own requests count too: opening a session visits the site's check page,
  so the first request on a new session waits for the per-IP pause.
- `GET /v1/pacing` shows the settings and the IPs resting now. Rests live in memory and
  start afresh after a restart.

### New routes are checked first

A route the gateway has not seen before (a new id, or a known id with a new exit IP) is
checked on every site it serves before a collector gets it: the gateway opens a pool
session on it, which visits the site's check page. A site no client has asked for pages in
the last 15 seconds is not checked: a check may pay for a CAPTCHA, and its session would go
unused. The same holds for a site whose pool is full of sessions with a good solve. A
route that fails is kept from that site's new sessions for 30 minutes. Two checks run at a time, each within the site's
pacing. A route that was missing for more than a day is new again when it returns.

### Sessions API

For clients that need the session itself (a real browser, their own HTTP stack):

| Request | Body | Answer |
|---|---|---|
| `POST /v1/sessions` | `{"site": "fiverr", "domains": []}` | `201` the session (route, `proxy_url`, cookies, User-Agent, `heartbeat_seconds`); `400` invalid; `503` no route (`retryable`) |
| `POST /v1/sessions/heartbeat` | `{"session_ids": ["..."]}` (up to 1000) | `200` `{"alive": [...], "ended": [...]}` |
| `POST /v1/sessions/{id}/check` | `{"url", "status", "headers": {}, "body": "<text, up to 1 MB>"}` | `200` `{"action": "continue" \| "replaced" \| "closed", "reason", ...}`; `404 unknown_session` |
| `DELETE /v1/sessions/{id}` | — | `{"closed": true \| false}` |
| `GET /v1/sessions` | — | Open sessions, without proxies or cookies |

A session lives while its holder renews it: every 10 s with `POST /v1/sessions/heartbeat`
(any `check` renews it too). A session not renewed for 15 s is closed and its IP returns
to the pool. `ended` in the answer lists sessions the gateway no longer has (closed,
expired, gateway restarted): open a new one.

`check` reports a response the client got. The gateway decides by its rules whether it
is a CAPTCHA or a block: `continue` (with new cookies when it solved a CAPTCHA),
`replaced` (a new session on another route) or `closed` (no session can be issued now).

### Status

| Request | Answer |
|---|---|
| `GET /v1/health` | `{"ok", "sessions", "version", "draining"}` |
| `GET /v1/solvers` | Per site: the order of CAPTCHA services, the current one and the ones set aside |
| `GET /v1/pacing` | Per site: pauses, rests, and the IPs resting now |
| `GET /v1/throughput` | Per site and route since start: answers by class, 429s, challenges, blocks, session warm-ups and CAPTCHA solves; `first_checks` for new routes |

### Python SDK

`request_gateway/client.py` is one file with no dependency for `fetch`
(`Session.http()` needs `curl_cffi`).

```python
from request_gateway.client import SessionClient, outcome

client = SessionClient()                      # http://127.0.0.1:18890
try:
    page = client.fetch(url)                  # page['status'], page['text']
except Exception as error:
    if outcome(error) == 'unavailable':
        ...                                   # wait error.retry_after (if any), then retry
    else:
        ...                                   # 'failed': retry the URL later
chunk = client.fetch(video_url, headers={'Range': 'bytes=0-1048575'})   # status 206, chunk['content']

session = client.create('fiverr')             # renewed from a background thread
http = session.http()                         # curl_cffi Chrome on the session's route
response = http.get(url)
if session.check(url, response) == 'replaced':
    http = session.http()                     # new route, new IP
session.close()
```

## The route provider API (port 18889)

A client that only needs an exit IP can use the route provider directly, without the
gateway. Nobody leases a route: the provider hands it to whoever asks and keeps nothing
for the client.

- `POST /v1/routes/next` with `{"domains": [...], "exclude": [...], "source": "tor" | "vpn"}`
  (all optional) answers `200` with `{"id", "service", "exit_ip", "latency_ms", "ends_at",
  "proxy_url"}`. Routes go round in turn: first the services whose routes live shortest,
  then the others, each from the lowest latency. `exclude` lists route ids, services or
  exit IPs the client does not want now. Without a healthy route:
  `503 no_healthy_provider` with `Retry-After`.
- Without `source`, Google domains get Tor first and VPN if Tor has nothing; other
  domains get VPN. A Tor route is one circuit, and its `ends_at` is at most 25 minutes
  ahead; a VPN route's `ends_at` is `null`.
- `proxy_url` is `http://<route id>@127.0.0.1:18888`: the user name selects the route, with
  no password. The proxy serves a route while it is listed: checked, healthy and on the
  same exit IP. When the IP changes or the route goes, its open connections close and new
  ones get `503 route_unavailable`; an unknown name gets `407`.
- `GET /v1/routes` lists the routes now, with `ready` (whether every route passed its first
  check). `GET /v1/routes/{id}` returns one route or `404`.
- `GET /v1/routes/watch` streams the same list as Server-Sent Events: a `snapshot` first,
  then `added`, `changed`, `removed` and `ready` events, each with the next `version`, and a
  comment line every 15 s. Missed events are not replayed: after a reconnect the client
  gets a new `snapshot`. A client 1000 events behind is disconnected.
- `GET /v1/status` is the provider's own state.

```bash
curl -s -X POST http://127.0.0.1:18889/v1/routes/next -d '{"domains": ["example.com"]}'
curl -N http://127.0.0.1:18889/v1/routes/watch
python -X utf8 -B -m request_gateway.route_provider.vpn_hub.client capacity   # per provider, no addresses
```

The SDK is `VPNHubClient` in `request_gateway/route_provider/vpn_hub/client.py`.

### The solver's entry (port 18886)

A solving service solves from the session's own exit IP, so it needs a way in from the
internet. The `pinggy` service keeps a Pinggy Pro tunnel and lets in only grants:
`POST http://127.0.0.1:18886/v1/grants {"route", "domains", "seconds"}` (30–1800 s,
default 600) returns an `external_proxy_url` with a password, for those domains and that
one route. `DELETE /v1/grants/{id}` revokes it; a grant also ends when its route goes or
changes IP. Without a ready tunnel: `503 external_bridge_unavailable`. Details:
[request_gateway/pinggy/README.md](request_gateway/pinggy/README.md).

## Configuration

Settings come from `.env` (copy [.env.example](.env.example); it lists every variable
`compose.yaml` reads, with its default) and from private files in `config/` (see
[config/README.md](config/README.md)). Neither goes into Git or into an image.

- **Ports.** `BIND_IP` (keep `127.0.0.1`), `HUB_PROXY_PORT`, `HUB_API_PORT`,
  `GATEWAY_PORT`, `PINGGY_API_PORT`.
- **Providers.** Counts, regions and CPU and memory limits per provider container
  (`PSIPHON_COUNT`, `OPERA_REGIONS`, `HIDE_ME_COUNTRIES`, `TOR_CIRCUITS`, `<PROVIDER>_CPUS`,
  `<PROVIDER>_MEMORY`, ...). Proton needs WireGuard configs in `config/wireproxy/`, WARP a
  `usque` registration in `config/warp/`.
- **CAPTCHA solving.** `CAPTCHAAI_API_KEY`, `CAPSOLVER_API_KEY`, `CAPZY_API_KEY`,
  `THE_IMPULSE_API_KEY`, and `PINGGY_TOKEN` for the solver's entry. Instead of a value,
  `<NAME>_FILE` may name a secret file mounted into the container (a Docker secret). Leave
  empty what you do not use.

**Security.** None of the APIs has authentication: the gateway's answers carry proxy
URLs and cookies, and the grants API returns passwords. Keep `BIND_IP=127.0.0.1` and never
publish these ports on `0.0.0.0` of a host reachable from the internet. All containers run
as unprivileged users with a read-only root file system, no capabilities and
`no-new-privileges`.

## Development

Python 3.11:

```bash
python -m pip install -r ci/requirements-test.txt
python -X utf8 -B request_gateway/check.py --quick   # guards, in seconds
python -X utf8 -B request_gateway/check.py --fast    # guards and the unit tests
python -X utf8 -B request_gateway/check.py           # guards and the whole test suite
```

The tests live in `tests/`: `unit/`, `integration/` and the smoke scripts CI runs against
the images in `container/` ([CONTRIBUTING.md](CONTRIBUTING.md) says which goes where).
They need no network beyond loopback and no secrets. To run the gateway from source
next to a running stack, on another port, taking routes from the same route provider:

```bash
REQUEST_GATEWAY_PORT=28890 python -X utf8 -B -m request_gateway.server
```

[CONTRIBUTING.md](CONTRIBUTING.md) has the conventions and the checks, and
[AGENTS.md](AGENTS.md) has the map of the code and the invariants that every change,
by a person or by a coding agent, must keep. The decisions behind the design are in
[docs/adr/](docs/adr/README.md), each with the tests that guard it; the code cites a
decision as `D-NNN`, which is the record `docs/adr/0NNN-*.md`.

## License

[MIT](LICENSE).
