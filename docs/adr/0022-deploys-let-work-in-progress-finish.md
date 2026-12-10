# ADR-0022: Deploys let work in progress finish

- **Status:** Accepted
- **Date:** 2026-11-23
- **Decided by:** the maintainer
- **Cited as:** `D-022`

## Context

Collectors work through queues: a task is claimed for a limited time, then retried. A deploy
or maintenance of the route service used to break their work in two ways. A client that waited
inside its SDK for the service to come back outlived its claim and lost its progress. A client
that saw the stop as an ordinary error spent an attempt, and could repeat a request whose outcome
it did not know, a paid one included.

## Decision

A deploy or maintenance window must not cost a client its progress, and must never make anyone
repeat a paid request.

- The route service has a maintenance mode: it refuses new routes with `503` and `Retry-After`,
  and keeps the routes already given until they are released.
- A client that gets this answer puts its task back in the queue without spending an attempt,
  instead of waiting inside its SDK past its claim.
- A request whose outcome is unknown is never repeated, a paid one least of all (see also
  ADR-0081).

## Alternatives

- Longer claims for every task: they hide a stop and keep tasks owned for nothing.
- A queue of the service's own in front of the clients: a second copy of the collectors' queues.

## Consequences

- **Pros:** a deploy is not a failure for a client, and no paid request is sent twice.
- **Costs:** clients must tell a maintenance answer from an error, and a deploy of the route
  service waits until the routes already given are released.

## Amendments

- **2026-12-02:** a deploy drains the routes given directly to clients before it replaces the
  route service's container, and brings the previous gateway back when that drain fails.
- **2026-12-07** (ADR-0154): the route provider holds nothing for a client, so there is no
  maintenance mode and nothing to drain. A deploy stops and starts `routes` under a live gateway.
- **2026-12-08** (ADR-0155): providers send their lists again within 15 s of a restart of the
  route provider, and a route comes back with the same id and exit IP, so the gateway's sessions
  keep their routes across a deploy.
- **2026-12-08:** the gateway is replaced beside the old one while the `edge` proxy holds its
  port: the new gateway starts and gets healthy, then the old one refuses new work and finishes
  what it has within `--gateway-grace` (600 s by default). Sessions live in the gateway's
  memory, so when the old gateway stops, its sessions end, and their clients get
  `unknown_session` and open new ones.

## Verification

- `tests/integration/deployment/test_deploy.py` — `BlueGreenGatewayTests` (the old gateway
  finishes its work), `DeployManagerTests.test_deploy_and_rollback_replace_routes_without_a_drain`
  and `LiveRoutesIntegrationTests.test_a_route_given_before_deploy_carries_bytes_after_deploy_and_rollback`
  (a route given before a deploy carries bytes after it)
