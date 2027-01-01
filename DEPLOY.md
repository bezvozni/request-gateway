# Deploying Request Gateway

The same stack runs on a Linux server and on a desktop, on any x86-64 (amd64) host with
Docker, through `docker compose`. [README.md](README.md) describes the services and
their APIs; this file covers building, running, updating and rolling back.

## 1. Prepare the host (once)

You need an x86-64 (amd64) host with Docker Engine 25 or later and the `docker compose`
plugin, and Python 3.11 for `deploy.py`. The gateway's health check uses `start_interval`, which
needs Engine 25.

**The route provider comes first.** The routes come from another stack,
`bezvozni/route-provider`, deployed from its own repository (D-157). It creates the Docker network
`ROUTES_NETWORK` (default `route-provider`), which `gateway` joins to reach it as
`routes`. Without that network Compose starts nothing here and says which one it did not find.
With the provider stopped, this stack runs and answers `503` until it is back.

```bash
git clone https://github.com/bezvozni/request-gateway.git
cd request-gateway
cp .env.example .env
```

The folder that holds `deploy.py` is the stack's root: by default compose reads `.env` from
it. Run `deploy.py` from the checkout the stack runs from.

**Private files outside the checkout.** A production checkout is best kept as plain code, so
that a new release never meets the keys and state of the old one. Put `.env` and
`.deploy-state.json` into a folder of their own and name it on every run:

```bash
python -X utf8 -B /srv/request-gateway/deploy.py --private-dir /srv/request-gateway.private deploy
```

`deploy.py` then gives compose that `.env` (`--env-file`).

Your own compose commands against such a stack, the `up` commands in this file included,
need the same `--env-file <folder>/.env`: without it compose reads no keys, and a service
it recreates starts without them.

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
(`docker compose -p <name>`) and its own host ports (`GATEWAY_PORT`), and `deploy.py` cannot manage it: use plain compose
for it.

Edit `.env` as needed (every setting has a working default):

- **Solvers.** The API keys of the CAPTCHA services you use (`CAPTCHAAI_API_KEY`,
  `CAPSOLVER_API_KEY`, `CAPZY_API_KEY`, `THE_IMPULSE_API_KEY`). Instead of a value,
  `<NAME>_FILE` may name a secret file mounted into the container (a Docker secret, for
  example); the key is read in place. `compose.yaml` mounts no such file itself.
- **The solver's entry.** Run the separate problem-solvers Pinggy stack on the same
  route-provider network. Set `PINGGY_URL=http://solver-pinggy:18886`. Configure its Pro
  token and state there. This gateway deploy never starts or restarts that stack.
- **Ports.** If the default host ports are taken, set others (`GATEWAY_PORT`). If the route provider's API is published on another port than `18889`, set
  `HUB_API_PORT` to it, so that `deploy.py status` can count the routes.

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

The route provider runs already (section 1). Build from source:

```bash
docker compose -p request-gateway up -d --build
```

Or, with a registry you can read, pull the images named by `IMAGE_REGISTRY` and
`RELEASE` in `.env`:

```bash
docker compose -p request-gateway pull
docker compose -p request-gateway up -d
```

## 3. Check that it works

```bash
curl -s http://127.0.0.1:18890/v1/health        # the gateway
curl -s http://127.0.0.1:18889/v1/routes        # the routes, and whether the first checks are done
python -X utf8 -B -m route_provider_client capacity   # per provider, no addresses
curl -s "http://127.0.0.1:18890/v1/fetch?url=https://trends.google.com/trends/?geo=US"
python -X utf8 -B deploy.py status              # images, digests and drift
```

`capacity` needs the provider's client, which is one file to install
([CONTRIBUTING.md](CONTRIBUTING.md), Setup).

## 4. Update and roll back with `deploy.py`

```bash
# Running images by immutable digest, and drift from the recorded release
python -X utf8 -B deploy.py status [--json] [--strict]

# Update the stack from IMAGE_REGISTRY (the tag is RELEASE from .env, or latest)
python -X utf8 -B deploy.py deploy

# A given release tag or commit image
python -X utf8 -B deploy.py deploy --release sha-<commit>

# Only the gateway; leave external stacks and old orphans untouched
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
- It starts `gateway`. It manages neither the route-provider stack nor the solver stack.
- If a deploy fails, it rolls back by itself: the services it replaced go back to their
  previous images, a service it had not reached yet stays as it was.
- `deploy --only <services>` touches those services and no others, with `--force` and in
  the automatic rollback too. It starts no dependency, no stopped neighbour and no
  `edge` (unless `gateway` is selected), and it leaves containers that `compose.yaml` does
  not name; only a full deploy (no `--only`) or `rollback` removes those. Its health checks
  cover the gateway if it was selected or ran before.

### How each service is replaced

- **The route provider** is replaced from its own repository, under a running gateway. Nobody
  leases a route, so there is nothing to drain. For a few seconds the sessions' requests through
  its proxy are refused. A route missing while its list is not `ready` closes no session, and it
  comes back with the same id and exit IP; a changed exit IP closes them at once.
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

### From a release that still held the route provider

Up to commit `a167554` this stack ran the route provider and the VPN containers too. The switch is
in the provider's repository (`DEPLOY.md`, section 6), with its rollback. What matters here:

- Its stack starts before this one is deployed, and both can keep the old volumes and ports.
- Deploy `--only gateway`. The stopped `routes`, provider and `tor` containers then stay for
  a rollback. **A deploy without `--only`, or `rollback`, removes them** as containers this
  `compose.yaml` does not name; their volumes stay.
- To go back, run `deploy.py` of the old checkout: `rollback` here returns the gateway image, not external provider or Pinggy containers.

## 5. Versions

CI publishes every image on each push to `main` as `latest` and `sha-<commit>`, and on
each release tag (`gw-*` or `v*`) under that tag. `deploy.py deploy --release <tag>`
deploys a given one and records its digests.

## 6. A gateway from source beside the stack

To try a change without touching the running stack, run the gateway on the host on
another port. It takes routes from the same route provider (`VPN_HUB_URL`, default
`http://127.0.0.1:18889`), needs the test dependencies and the provider's client installed
([CONTRIBUTING.md](CONTRIBUTING.md), Setup), and keeps its state in the `state/` folders of the checkout it
runs from:

```bash
REQUEST_GATEWAY_PORT=28890 python -X utf8 -B -m request_gateway.server
curl -s http://127.0.0.1:28890/v1/health
```

Without `REQUEST_GATEWAY_PORT` the process tries port `18890`, the stack's gateway port.
In the stack the gateway always listens on `18890` inside the compose network; the host
port is the edge's `GATEWAY_PORT`.

## Security

- All host ports bind to `127.0.0.1` by default. None of the APIs has authentication, and they
  return grant passwords and cookies. Do not set `BIND_IP=0.0.0.0` on a host reachable from the
  internet.
- Secrets (`.env`) stay on the host. They never go into Git or into an image.
- Every container runs as an unprivileged user with `read_only: true`, `cap_drop: [ALL]`
  and `no-new-privileges:true`.

## Solver extraction transition (D-159)

Code migration does not switch production. Before an explicitly authorized rollout:

1. Confirm the solver wheel hash, its independent checks, gateway contract checks and
   the published solver image digest. Keep the unchanged provider client pin.
2. Prepare a separate solver Compose project and private state location. Preserve existing
   paid-task journals and grant lifetime; do not copy, replay or rewrite unknown tasks.
3. Drain affected sessions under an operational plan before stopping the old Pinggy
   owner. Never run competing owners of the same tunnel token or task journal.
4. Start the new Pinggy stack on `ROUTES_NETWORK`, verify its status and isolated grant
   behavior, then switch gateway to the matching image and `PINGGY_URL`.
5. Preserve old gateway/Pinggy image digests and private state for rollback. Rollback
   restores the old owners only after the replacement owners have stopped cleanly.

Only a complete deploy removes old orphan containers. A partial gateway deploy leaves
orphans untouched; explicitly account for the old Pinggy container during transition.
No command in this document authorizes performing that production transition now.
