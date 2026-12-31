# ADR-0157: The route provider is another repository, used through its client package

- **Status:** Accepted
- **Supersedes:** ADR-0122, ADR-0131 and ADR-0153 in this repository; they stand in the route
  provider's
- **Date:** 2026-12-31
- **Decided by:** the maintainer
- **Cited as:** `D-157`

## Context

The route provider knew nothing of the gateway, but it was released with it: one tag, one CI and
one deploy, so each commit gave its containers new images and a full deploy restarted every
VPN client. The session manager and the solver's entry imported modules from the middle of its
server.

## Decision

- **The provider's server lives only in its own repository**, `route-provider`, with its tests,
  images, CI, deploy and decisions. No copy and no fallback stay here.
- **This repository uses its client package**, `route_provider_client`: the API client, the
  follower of the stream, the source rules, and the four functions the solver's entry needs to
  relay a connection and check its destination.
- **The client is a wheel in `vendor/`, pinned by sha256** in `ci/requirements-provider.txt`. The
  images, CI and a run from source install that one file. The provider's repository is private,
  and this one must build without access to it.
- **The solver's entry keeps its own check of a destination**, against its grant's domains, before
  it connects. Only the function comes from the package.
- **The two stacks meet on a Docker network** the provider's stack creates (`ROUTES_NETWORK`).
  Compose refuses to start this stack without it. A deploy here neither touches the provider nor
  waits for it.

## Alternatives

- The provider stays a module here and gets a release of its own: the images would part, but
  CI, tags and rules would not, and an import into the server would stay one line away.
- A copy of the network helpers here: two owners of an address check.
- The client from a package index or a Git address: a build here would need access to a private
  repository.

## Consequences

- **Pros:** a deploy of the gateway leaves the VPN clients running, and the provider is updated and
  rolled back by itself. A build here cannot reach into the server.
- **Costs:** a change of the contract takes two pull requests, the provider's first. The provider's
  stack starts first. This repository no longer runs on its own: whoever uses it needs a route
  provider that keeps the same contract.

## Verification

- `tests/integration/test_api.py` — no server code here; the installed client is the pinned one
- `request_gateway/conventions.py` — nothing imports the server, run by `check.py --quick`
- `tests/integration/test_images.py` — each image installs the pinned client
- `tests/integration/test_route_contract.py` — the gateway and the solver's entry on the contract,
  the destination check included
- `tests/integration/deployment/test_deploy.py`, `tests/container/deploy_smoke.py` — the stack on
  the provider's network; a deploy leaves the provider alone

Not covered by a test here: that `tests/support/routes.py`, the stub these tests run on, answers as
the real server. The provider's repository tests its server against the same contract.
