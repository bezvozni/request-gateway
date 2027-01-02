# ADR-0159: Consume the protection SDK from its own package

- **Status:** Accepted
- **Date:** 2027-01-01
- **Decided by:** The owner, solver and Pinggy extraction

## Context

Protection/provider logic and Pinggy were bundled into the gateway. A separate owner is
needed without changing the gateway HTTP API, live context, routing or paid-task safety.

## Decision

Consume the pinned problem-solvers wheel through its public SDK and shared helper
contract. Remove the old runtime implementations and root solver reexports. The gateway
retains its HTTP context, cookies, route choice, pacing and pool. SDK application and
verification run in that original process/context. Keep regression tests against the
installed dependency; the new repository also verifies its independent package.

Pinggy belongs to the solver project's separate stack on the route-provider network.
The gateway connects to solver-pinggy:18886 and deploys only its own gateway/edge. Keep
partial-deploy and rollback semantics; test generic multi-service logic on explicit
fake services, and test actual gateway-only Compose separately. Retain the provider
client version/hash. A source merge is not a production switch or state migration.

## Alternatives

Permanent legacy import wrappers or copied solver code would create a second owner.
Checking a solution in a second HTTP context would not prove acceptance in the caller.
A new remote task API or provider redesign is outside this behavior-preserving change.

## Consequences

Source builds vendor an immutable SDK artifact. Independent SDK and caller contract CI
must pass before rollout. A separate operational transition must record versions and
volumes, drain work/grants, preserve unknown receipts, and support rollback.

## Verification

- `tests/integration/test_solver_contract.py` — SDK identity/pin and real stack ownership.
- `tests/integration/deployment/test_deploy.py` — partial selection and rollback regressions.
- `tests/integration/test_route_contract.py` — public route API/SSE and grant revocation.
- `tests/container/deploy_smoke.py` — isolated real Compose rehearsal on stub images.
