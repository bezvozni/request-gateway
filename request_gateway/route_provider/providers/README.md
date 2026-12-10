# VPN providers

Each folder holds one provider: where its client comes from, what the network is for, what the
free tier allows, how it is set up and what it is good for. Private keys, probe results and
other state live only in the provider's `state` folder, never in Git.

| Provider | Our transport | Free access |
|---|---|---|
| [Opera](opera/README.md) | Third-party `opera-proxy` to Opera's network | No account, no traffic quota; many exits through one pool process |
| [Psiphon](psiphon/README.md) | Psiphon's official console `tunnel-core` | No account; one client per egress region |
| [Proton](proton/README.md) | Third-party `wireproxy` with official WireGuard configs | One tunnel per free account, no monthly quota |
| [WARP](warp/README.md) | Third-party `usque` (MASQUE) | One device registration; one route |
| [hide.me](hide_me/README.md) | Our own adapter for the browser extension's API | A few locations with short-lived SOCKS ports |
| [Windscribe](windscribe/README.md) | Third-party extension proxy client | Not in use: no container and no working login |

None of this promises a number of IPs or that a free network is always up. The live numbers
are in `GET /v1/status` of the route provider. Do not add up IPs across rows: the route
provider removes duplicates itself. A session never moves to another route.

## Containers

Every provider in use (Opera, Psiphon, hide.me, Proton, WARP) runs in its own container. Its
folder holds everything that belongs to it:

- `Dockerfile`: installs only its program, pinned by sha256;
- `container.py`: reads the settings from the environment (`.env`) and decides which clients
  to run and which routes to give the route provider;
- `provider.json`: the service's catalogue entry. Its `exit_ip_behavior` says whether the exit
  IP changes on reconnect (`rotates_on_reconnect`), stays per route (`fixed_per_route`) or is
  not known (`unverified`). A rotating service needs `pin_discovery_exit: false` in
  `docker/routes-stack.json`, or the route provider rejects its routes (D-122); `check.py`
  checks this.

Its tests are apart from the code, in `tests/unit/route_provider/providers/<name>/`.

The shared [`supervisor.py`](supervisor.py) does the rest, the same way for every provider: it
starts the clients, restarts the ones that exit, and sends the provider's whole list of routes
to the route provider (`PUT /v1/providers/<name>/routes` at `ROUTES_URL`) whenever it changes
and every 15 seconds. A new number of routes needs no restart of `routes`. On stop the
provider sends nothing, so a restart with the same settings keeps its routes; the route
provider forgets a provider that has been silent for 60 seconds. Tor ([`tor/`](../tor/README.md))
works the same way, with an adapter instead of a fixed list of routes.

`python -m request_gateway.route_provider.providers.<name>.container --plan` prints the plan
and checks that its programs are installed, without starting anything.

There are no chains (one provider through another): Psiphon through Opera took about six CPU
cores for 18 clients. CPU and memory limits, the move to a new release and the rollback are in
[DEPLOY.md](../../../DEPLOY.md).

## Adapters: a provider finds its own routes

A provider's strength is how well its adapter finds exits, so finding new exits lives in the
provider's container, not in the route provider. An adapter is built on the shared
[`finding.py`](finding.py):

- it looks in its own thread, on its own schedule;
- it keeps what it found and when it looks next in `finder.json` in its state folder, so a
  restarted container serves the same routes at once;
- it never drops what it found: the route provider stops listing a route that fails its own
  checks;
- it tells the supervisor which clients to run (`clients()`) and gives the routes (`routes()`).

| Provider | Adapter | What it looks for | How often | Limit |
|---|---|---|---|---|
| Opera | [`opera/exits.py`](opera/exits.py) | Pool exits: scans the /24 ranges of Opera's servers and adds them to the file `direct.py` rereads | At once while it knows no exit, then every 6 h (`OPERA_DIRECT_SCAN_SECONDS`) | 400 exits |
| Psiphon | [`psiphon/regions.py`](psiphon/regions.py) | Regions from the `AvailableEgressRegions` notice in the clients' logs: one client for each region no own client asks for | 2 min after the start, then every hour (`PSIPHON_FIND_SECONDS`) | `PSIPHON_MAX` clients in all (65) |
| hide.me | [`hide_me/locations.py`](hide_me/locations.py) | Locations from the extension's server list, two at a time, after `HIDE_ME_COUNTRIES` | Every 30 min (`HIDE_ME_FIND_SECONDS`) | `HIDE_ME_MAX` (8; about 25 MiB per location in a 256 MiB container) |

Proton and WARP have nothing to look for: they have one config per route.
