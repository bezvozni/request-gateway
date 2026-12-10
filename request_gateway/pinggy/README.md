# pinggy: the CAPTCHA solver's way in from the internet

A CAPTCHA service solves in its own browser, on its own machines. To solve on the same route as
the session, that browser needs a way in from the internet. This service gives it one: a Pinggy
Pro tunnel and an entry that lets in only a grant. It runs in its own container.

The route provider knows nothing about the solver. The entry passes the browser's connection on
to the route provider's proxy, with the route id as the user name, like any other client.

## Grants

A grant lets the solver's browser make one solve:

- on one route from the route provider's list, and only while the route keeps the exit IP it
  was listed with;
- only to the session's domains: the target and the solver's own domains;
- for 30 to 1800 seconds (600 by default), never past the route's own end (`ends_at`);
- with a user name and password in its address: `external_proxy_url` =
  `http://<grant_id>:<password>@<tunnel host>:<tunnel port>`.

The entry faces the internet, so without a grant it lets no one in. Otherwise anyone who found
the address could use the gateway's VPN routes. A grant works on any route, Tor's included.
Whether a site's solver may work on Tor is the site's rule (D-124).

A grant ends:

- after the solve: `DELETE /v1/grants/{id}`. `ManagedSession` revokes its grant itself;
- at its time;
- when its route leaves the list or shows another exit IP. The service follows the route
  stream (`GET /v1/routes/watch`) and ends such grants at once. After a reconnect it
  compares the stream's `snapshot` with its grants, so changes missed while the stream was
  down still end them. While the stream is down, each new connection asks the route provider
  about its route. The route provider itself closes the open connections of a route whose
  exit IP changed;
- when the tunnel's address changes, since the grant's URL names it. Pinggy Pro keeps one TCP
  port, so after a reconnect the address is usually the same and grants survive;
- when the service stops: it revokes every grant.

An ended grant closes its open connections. The destinations its browser was refused (at most
20 per grant) go to `refused-destinations.jsonl`: host and port only, never the password.

## API (port 18886)

| Method | Path | Meaning |
|---|---|---|
| POST | `/v1/grants` | `route`, `domains`, `seconds` (30–1800) → 201 `{grant_id, route, exit_ip, domains, ends_at, external_proxy_url}` |
| DELETE | `/v1/grants/{id}` | Revoke a grant: `{"revoked": true\|false}` |
| GET | `/v1/status` | The number of grants, tunnel readiness (`external_ready`, `external_health`), whether the route stream is followed (`routes_followed`), traffic by each grant's first domain. No addresses or passwords |
| POST | `/v1/external/restart` | Reconnect the tunnel. Grants end only if the address changes |

A grant is refused with:

- `503 external_bridge_unavailable`: the tunnel is not ready;
- `404 unknown_route`: the route is not in the route provider's list;
- `503 routes_unavailable`: the route provider did not answer, or the route has no usable
  proxy or exit IP;
- `400` for a bad request: `invalid_domains`, `grant_seconds_must_be_30_to_1800`,
  `invalid_request`.

`POST /v1/external/restart` answers `400 pinggy_token_missing` without a token and
`409 external_restart_in_progress` while a restart runs.

The client is `PinggyClient` in [`client.py`](client.py). `PINGGY_URL` names the service
(default `http://127.0.0.1:18886`); in compose the gateway uses `http://pinggy:18886`.

```python
from request_gateway.pinggy.client import PinggyClient

grants = PinggyClient()
grant = grants.grant(route['id'], ('api.ipify.org', 'example.com'), seconds=600)
external = grant['external_proxy_url']   # for the solver's browser
grants.revoke(grant['grant_id'])
```

## The tunnel

The way in is a Pinggy Pro tunnel. The service runs `ssh` with the account token
(`PINGGY_TOKEN`, or a file named by `PINGGY_TOKEN_FILE`) as `<token>+tcp@pro.pinggy.io`. The
tunnel has no time limit and keeps one TCP port.

There is no anonymous Pinggy Free fallback: a Free tunnel ends every 60 minutes and changes its
address, which would cut every grant short. Without a token the entry stays off: at start the
service logs `external_unavailable` with the reason `pinggy_token_missing`, and grant requests
get `external_bridge_unavailable`.

The service reconnects a dropped tunnel itself, at most once every 60 seconds.

The readiness check:

- runs about every 5 seconds, takes at most 10 seconds, and its result counts as fresh for
  30 seconds;
- resolves the tunnel's host with the system DNS;
- checks that the `ssh` process is alive and that the entry, reached through the tunnel,
  answers `407` with the realm `VPN Hub`.

A failed check stops new grants at once. It does not touch grants already given or their
connections.

`GET /v1/status` has `external_health` with `ready`, `alive`, `error`, `age_seconds` and
`checking`. The possible errors are `external_bridge_unavailable`, `external_dns_unavailable`,
`external_endpoint_timeout`, `external_endpoint_not_proxy`, `external_endpoint_unreachable`,
`external_endpoint_unchecked` and `external_endpoint_stale`. Reading the status starts no check
and shows neither the tunnel's address nor any password.

Pinggy's documentation: https://pinggy.io/docs/tcp_tunnels/. A ready tunnel does not prove that
a particular solver's network can reach it.

## Running it

In compose this is the `pinggy` container: `python -m request_gateway.pinggy`. Variables:

| Variable | Meaning |
|---|---|
| `PINGGY_TOKEN`, `PINGGY_TOKEN_FILE` | The Pinggy Pro token, or a file holding it |
| `VPN_HUB_URL` | The route provider's API (`http://routes:18889` in compose) |
| `PINGGY_HOST`, `PINGGY_API_PORT` | Where the API listens: `127.0.0.1:18886` by default, `0.0.0.0:18886` in the container. The API has no authentication and returns grant passwords: compose publishes it only on `BIND_IP` (default `127.0.0.1`); never publish it on `0.0.0.0` of a host that faces the internet |
| `PINGGY_STATE_DIR` | The state folder (default `request_gateway/pinggy/state`) |
| `PINGGY_CONFIG` | An optional JSON file: `ssh_host`, `ssh_port` (443), `startup_timeout` (45 s) |

The entry itself listens on `127.0.0.1:18887` inside the container; only the tunnel connects
to it.

State files: `pinggy/` holds the tunnel's `ssh.log`, `known_hosts` and `endpoint.json`;
`external_error.json` holds the last failed reconnect (time and error type);
`refused-destinations.jsonl` is the log of refused destinations.

Why a separate service:

- during a deploy two gateways run side by side, and one tunnel with a fixed address
  cannot belong to both;
- the route provider only hands out routes and knows nothing about the solver.

## Files

- `entry.py`: the service `PinggyEntry`: the route provider's routes, grants, the tunnel, the
  API and `main`;
- `grants.py`: grants: what a grant allows, when it ends, the refused destinations' log;
- `proxy.py`: the entry: one connection of the solver's browser, on a grant, to the route's
  proxy;
- `errors.py`: `EntryError`, a refusal with a code and an HTTP status;
- `tunnel.py`: the tunnel and its readiness;
- `client.py`: `PinggyClient`;
- `Dockerfile`.
