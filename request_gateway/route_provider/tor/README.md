# Tor provider

Tor is one of the route provider's providers, in its own container, beside the VPN
providers. Its adapter keeps a stock of Tor circuits and sends them to the route
provider as routes, through the same API as every VPN provider
(`PUT /v1/providers/tor/routes`). The route provider then checks, lists and proxies them
like any other route. There is no Tor code in the route provider itself; it only chooses,
by domain, when Tor goes first (D-153, D-155; see [../README.md](../README.md)).

## Files

- `Dockerfile` and `container.torrc`: the `tor` service of `compose.yaml`.
- `container.py`: the container's plan for the shared
  [`providers/supervisor.py`](../providers/supervisor.py): the `tor` process and the
  adapter. `python -m request_gateway.route_provider.tor.container --plan` prints it.
- `circuits.py`: `TorCircuits`, the adapter.

## How it works

- **Client only.** `container.torrc` sets `ClientOnly 1`, `ORPort 0`, `ExitRelay 0`,
  `ExitPolicy reject *:*` and no bridge: the host never relays or exits anyone else's
  traffic.
- **One user name, one circuit.** Tor's HTTP CONNECT port 19051 runs with
  `IsolateSOCKSAuth NoIsolateClientAddr`: each proxy user name gets its own circuit, the
  same one whether the adapter or the route provider connects. So one Tor process gives
  many exits, and a route is one user name.
- **The stock.** The adapter keeps `TOR_CIRCUITS` circuits (default 6, from 1 to 32), each
  with its own user name. It reads each circuit's exit IP through it and names the route by
  that exit (`tor-198-51-100-10`). A new circuit whose exit is already a route is dropped:
  repeated exits are one route.
- **Ends.** Tor builds a new circuit for new connections once one is older than
  `MaxCircuitDirtiness` (1800 s). So a route ends 1500 s after its exit was first seen
  (`ends_at`), and the adapter builds a successor 300 s before that.
- **One exit per circuit.** `container.torrc` sets `ConfluxEnabled 0`: Conflux sets of two
  legs die when either leg does, which made routes end about twice as often (#16). It also
  sets `CircuitStreamTimeout 60`, above the route provider's 20 s wait for the CONNECT
  answer: by default Tor moves a stream that waits 10 s for a slow exit onto a new circuit
  with another exit, and a client could get an exit other than the one it is pinned to.
- **Rechecks.** Every 120 s the adapter reads each circuit's exit again and drops a circuit
  whose exit changed. The route provider stops listing such a route sooner, on its own
  check, because the route is pinned to its exit.
- **Sending.** The supervisor sends the list to the route provider at once on a change and
  every 15 s. Clients get Tor routes from the route provider: `next` with `"source": "tor"`,
  or by Google domains, then the route's `proxy_url` on the shared proxy.
- **Port.** Port 19051 is not published on the host: only the adapter and the route
  provider use it.
- **Turning it off.** `docker compose stop tor`. After a minute without its list the route
  provider forgets its routes, and Google requests get VPN routes.

## Rules

- **Tor is a separate provider, never part of the Hub (D-124).** The route provider sits on
  top; the Hub and Tor talk to the rest only through its interfaces. Do not build Tor into
  the Hub, not even as temporary routes.
- **Whether a site may use Tor is decided by site (D-121, D-124).** The route provider sends
  only Google destinations to Tor first. The solver's entry (`request_gateway/pinggy/`)
  can grant any route, Tor's included; whether a site's solver may work on Tor is that
  site's rule.

## What Tor suits

Probes from November and December 2026:

| Site | Tor fits? | Observation |
|---|---|---|
| Google Trends | yes | 30 of 30 exits worked; with the collector's request pattern, 309 of 320 requests passed, 6 of 8 exits took 40 requests in a row without an error, and Google never showed a CAPTCHA |
| Fiverr | only without a solver, on about 35 % of exits | 44 of 126 exits got no CAPTCHA; on the rest neither The Impulse (0 of 11) nor Capzy (0 of 8) solved it |
| Upwork | no | 29 of 30 answers were "Blocked - Upwork", one a challenge |
| Freelancehunt | no | 30 of 30 answers were "Attention Required! \| Cloudflare" |

The decisions drawn from them are D-121 (no Tor for Freelancehunt and Upwork) and D-124
(Tor for Google Trends).
