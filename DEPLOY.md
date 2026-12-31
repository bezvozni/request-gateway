# Deploying Request Gateway

The same stack runs on a Linux server and on a desktop, on any x86-64 (amd64) host with
Docker, through `docker compose`. [README.md](README.md) describes the services and
their APIs; this file covers building, running, updating and rolling back.

## 1. Prepare the host (once)

You need an x86-64 (amd64) host with Docker Engine 25 or later and the `docker compose`
plugin, and Python 3.11 for `deploy.py`. Several provider images download amd64-only
binaries, so an ARM host fails with `exec format error`; the gateway's health check uses
`start_interval`, which needs Engine 25.

```bash
git clone https://github.com/bezvozni/request-gateway.git
cd request-gateway
cp .env.example .env
```

The folder that holds `deploy.py` is the stack's root: by default compose reads `.env` and
`config/` from it. Run `deploy.py` from the checkout the stack runs from.

**Private files outside the checkout.** A production checkout is best kept as plain code, so
that a new release never meets the keys and state of the old one. Put `.env`, `config/`
and `.deploy-state.json` into a folder of their own and name it on every run:

```bash
python -X utf8 -B /srv/request-gateway/deploy.py --private-dir /srv/request-gateway.private deploy
```

`deploy.py` then gives compose that `.env` (`--env-file`) and `CONFIG_DIR=<folder>/config`,
which `compose.yaml` mounts as `/config` (the default is `./config`). It always sets
`CONFIG_DIR` so, whatever `.env` says.

Your own compose commands against such a stack, the `up` commands in this file included,
need the same `--env-file <folder>/.env`: without it compose reads no keys, and a service
it recreates starts without them. Put `CONFIG_DIR=<folder>/config` into that `.env` as well,
as an absolute path (compose resolves a relative one against the checkout), so that your
commands mount the same configs as `deploy.py`.

Nothing starts without `.env`:

- With `--private-dir`, every command refuses a folder that does not hold `.env`, since a
  wrong path would otherwise show an empty stack as healthy.
- Without it, `deploy` and `rollback` refuse a checkout without `.env`, so a deploy run from
  the wrong folder changes nothing instead of starting every service without keys.
  `--allow-missing-env` runs them on the defaults anyway.

A refusal exits with code 2 before anything is touched.

**One stack per host.** `deploy.py` always manages the compose project
`request-gateway`. A second checkout run the same way would recreate the first stack's
containers and share its volumes. A second stack on one host needs its own project name
(`docker compose -p <name>`) and its own host ports (`HUB_PROXY_PORT`, `HUB_API_PORT`,
`GATEWAY_PORT`, `PINGGY_API_PORT`), and `deploy.py` cannot manage it: use plain compose
for it.

Edit `.env` as needed (every setting has a working default):

- **Solvers.** The API keys of the CAPTCHA services you use (`CAPTCHAAI_API_KEY`,
  `CAPSOLVER_API_KEY`, `CAPZY_API_KEY`, `THE_IMPULSE_API_KEY`). Instead of a value,
  `<NAME>_FILE` may name a secret file mounted into the container (a Docker secret, for
  example); the key is read in place. `compose.yaml` mounts no such file itself.
- **The solver's entry.** A Pinggy Pro token (`PINGGY_TOKEN`, or `PINGGY_TOKEN_FILE`). Only
  the `pinggy` service reads it. Pro gives a tunnel with no time limit and a persistent
  TCP port; there is no free fallback. Without a token the entry stays off and grants
  answer `503 external_bridge_unavailable`, so leave it empty if you use no solver.
- **Psiphon.** `PSIPHON_COUNT` to fit the host's memory (default `20`, about 45 MiB per
  client). More than about 60 clients from one IP add no new exits.
- **Ports.** If the default host ports are taken, set others (`HUB_PROXY_PORT`,
  `HUB_API_PORT`, `GATEWAY_PORT`, `PINGGY_API_PORT`). A route's `proxy_url` names the
  published proxy port, so a client on the host uses it as it is; inside the compose
  network the services still talk to `routes:18888`.

Private provider configs (Proton, WARP, known Opera exits) go into `config/`: see
[config/README.md](config/README.md).

**Images.** Each image is `IMAGE_REGISTRY/<service>`. The images in the default registry
(`IMAGE_REGISTRY=ghcr.io/bezvozni/request-gateway`) may not be public; then a pull, and a
plain `deploy.py deploy`, is denied. Build them locally
(`docker compose build`, `deploy.py deploy --build`), or set `IMAGE_REGISTRY` to a
registry you can read, such as the one your own fork's CI publishes to. If that registry
needs a login, log in once:

```bash
echo "$REGISTRY_TOKEN" | docker login ghcr.io -u <user> --password-stdin
```

## 2. First start

`deploy.py` manages the compose project `request-gateway`. Give your own compose
commands the same `-p request-gateway`, so both act on one stack.

Build from source:

```bash
docker compose -p request-gateway up -d --build
```

Or, with a registry you can read, pull the images named by `IMAGE_REGISTRY` and
`RELEASE` in `.env`:

```bash
docker compose -p request-gateway pull
docker compose -p request-gateway up -d
```

On its first start `opera` scans Opera's direct endpoints (about 20–40 s) when it knows
none (no `config/opera-endpoints.json`, nothing found before) and keeps what it finds in
its volume; its pool routes appear after the scan. It scans again every 6 hours
(`OPERA_DIRECT_SCAN_SECONDS`) and adds new exits.

## 3. Check that it works

```bash
curl -s http://127.0.0.1:18890/v1/health        # the gateway
curl -s http://127.0.0.1:18889/v1/routes        # the routes, and whether the first checks are done
python -X utf8 -B -m request_gateway.route_provider.vpn_hub.client capacity   # per provider, no addresses
curl -s "http://127.0.0.1:18890/v1/fetch?url=https://trends.google.com/trends/?geo=US"
python -X utf8 -B deploy.py status              # images, digests and drift
```

`capacity` runs from the repository root: it reads the provider catalogue from
`request_gateway/route_provider/providers/*/provider.json`.

## 4. Update and roll back with `deploy.py`

```bash
# Running images by immutable digest, and drift from the recorded release
python -X utf8 -B deploy.py status [--json] [--strict]

# Update the stack from IMAGE_REGISTRY (the tag is RELEASE from .env, or latest)
python -X utf8 -B deploy.py deploy

# A given release tag or commit image
python -X utf8 -B deploy.py deploy --release sha-<commit>

# Only some services, e.g. the gateway, leaving the providers, routes and tor running
python -X utf8 -B deploy.py deploy --only gateway

# Build locally instead of pulling (needed when you cannot pull from IMAGE_REGISTRY)
python -X utf8 -B deploy.py deploy --build

# Back to the exact images that ran before the last deploy
python -X utf8 -B deploy.py rollback
```

**Upgrading from the old image names.** The images used to be
`ghcr.io/bezvozni/request-gateway-<service>` (the gateway's without a suffix), and
`.env.example` set `IMAGE_REGISTRY=ghcr.io/bezvozni`. A `.env` copied from it now
points at `ghcr.io/bezvozni/<service>`, which nothing publishes: set
`IMAGE_REGISTRY=ghcr.io/bezvozni/request-gateway` or delete the line. A wrong value fails
safely: `deploy.py deploy` pulls and resolves every image before it stops anything, so a
pull that is denied leaves the running stack as it was.

Every command takes `--private-dir <folder>` before its name when the private files live
outside the checkout (section 1).

Other options: `--no-pull` (use images already present), `--force` (recreate even when
the digests match), `--fail-on-mismatch` (stop before touching anything if the running
stack drifted from the record), `--health-timeout` and `--gateway-grace` (seconds an old
gateway has to finish its work, default 600). `status --strict` exits non-zero on drift
or an unhealthy service.

What `deploy.py` guarantees:

- It records the immutable digest of every image that ran before the deploy in
  `.deploy-state.json` (kept out of Git, beside `.env`), so `rollback` returns to exactly
  those images.
- It shows drift between that record and the running containers before it changes
  anything.
- It starts `routes` first, then the providers, `tor`, `pinggy` and `gateway`.
- If a deploy fails, it rolls back by itself: the services it replaced go back to their
  previous images, a service it had not reached yet stays as it was.
- `deploy --only <services>` touches those services and no others, with `--force` and in
  the automatic rollback too. It starts no dependency, no stopped neighbour and no
  `edge` (unless `gateway` is selected), and it leaves containers that `compose.yaml` does
  not name; only a full deploy or `rollback` removes those. Its health checks cover what
  it selected and whichever of `routes` and `gateway` ran before it.

### How each service is replaced

- **`routes`** is stopped and started under a running gateway. Nobody leases a route, so
  there is nothing to drain or restore. Its open proxy connections close, and for a few
  seconds the sessions' requests through the proxy are refused. After a start the route
  list is empty until the providers send theirs (within 15 s), and `ready` stays `false`
  for the first 30 s and then until every route is checked. Until then a route missing
  from the list does not close its sessions, and it comes back with the same id and exit
  IP; a changed exit IP closes them at once.
- **`gateway`** is replaced without downtime. The `edge` (Caddy, `docker/edge/Caddyfile`)
  holds the gateway port and forwards to every running gateway container. `deploy.py`
  starts the new gateway beside the old one, waits until Docker reports it healthy, then
  stops the old one. A stopping gateway takes no new work: it answers
  `503 shutting_down` with `X-Gateway-Draining: 1`, and the edge sends that request to
  the new gateway. The old one finishes what it has, a paid CAPTCHA solve included, within
  `--gateway-grace`. A request no gateway takes yet waits at the edge up to 30 s, then gets
  `503 gateway_unavailable` with `retryable: true`. A new gateway that never gets healthy
  is removed, and the old one keeps serving. `rollback` takes the same path.
- **Sessions** live in the memory of the gateway that opened them. After a gateway
  update, a client's next heartbeat lists its old sessions as `ended` (and a `check` gets
  `404 unknown_session`), and the client opens new ones. Each gateway keeps its own
  pacing; while both run, the old one only finishes its work.
- **`edge`** is started when it is not running and otherwise left alone. To apply a
  change to the Caddyfile or the Caddy image, recreate it, which drops its connections
  for a second:

  ```bash
  docker compose -p request-gateway up -d --force-recreate edge
  ```

### Providers

Each provider runs in its own container with its own limits (`<PROVIDER>_CPUS` and
`<PROVIDER>_MEMORY` in `.env`; `docker stats` shows what each uses). It starts its clients,
restarts a client that died (after 5 to 60 s), and sends its whole list of routes to
`routes` at once on a change and every 15 s. `routes` keeps nothing on disk, and it
forgets a provider that sent nothing for 60 s, together with its routes.

- New provider settings (counts, countries, configs) take effect with
  `docker compose -p request-gateway up -d <name>` or `deploy.py deploy --only <name>`;
  `routes` and the gateway keep running. The provider sends its new list after it starts:
  `routes` checks the new routes before handing them out; removed routes, and routes with
  a new address or exit, leave the list, their connections and grants close, and the
  gateway closes their sessions. Other routes are untouched.
- `routes` rejects a list with an error as a whole (`400`) and keeps the previous routes;
  the provider logs `routes_push_failed`. A route id another provider owns gets
  `409 route_id_taken`.
- A restart with the same settings changes no routes: while the clients come up, the
  checks see them unhealthy.
- To turn a provider off in `.env` (it then runs no client and sends an empty list):
  `PSIPHON_COUNT=0`; `HIDE_ME_COUNTRIES=,` (a lone comma: blank items are dropped);
  `OPERA_REGIONS=,` for Opera's regional clients and `OPERA_DIRECT_ENABLED=0` for its
  pool. Proton and WARP run nothing without their configs in `config/`. An empty value
  does not work: compose replaces it with the default.
- Or stop any provider, Tor included, with
  `docker compose -p request-gateway stop <name>`: after 60 s of silence `routes` forgets
  its routes, and until then they are unhealthy and not handed out. A stopped service
  starts again with the next full `deploy.py deploy` or `docker compose up`.

## 5. Versions

CI publishes every image on each push to `main` as `latest` and `sha-<commit>`, and on
each release tag (`gw-*` or `v*`) under that tag. `deploy.py deploy --release <tag>`
deploys a given one and records its digests.

## 6. A gateway from source beside the stack

To try a change without touching the running stack, run the gateway on the host on
another port. It takes routes from the same route provider (`VPN_HUB_URL`, default
`http://127.0.0.1:18889`) and keeps its state in the `state/` folders of the checkout it
runs from:

```bash
REQUEST_GATEWAY_PORT=28890 python -X utf8 -B -m request_gateway.server
curl -s http://127.0.0.1:28890/v1/health
```

Without `REQUEST_GATEWAY_PORT` the process tries port `18890`, the stack's gateway port.
In the stack the gateway always listens on `18890` inside the compose network; the host
port is the edge's `GATEWAY_PORT`.

## Security

- All host ports bind to `127.0.0.1` by default. None of the APIs has authentication, the
  proxy on `18888` lets in anyone who names a route id, and the APIs return grant
  passwords and cookies. Do not set `BIND_IP=0.0.0.0` on a host reachable from the
  internet.
- Secrets (`.env`, `config/*.json`, `config/wireproxy/*`, `config/warp/*`) stay on the
  host. They never go into Git or into an image.
- Every container runs as an unprivileged user with `read_only: true`, `cap_drop: [ALL]`
  and `no-new-privileges:true`.
