# Architecture Decision Records (ADR)

Consequential decisions of this repository, each tied to the tests that enforce it.

## How the code cites them

Code, tests and documents cite a decision as `D-NNN`. Its record is the file here with the same
number: `D-142` is [0142](0142-paid-route-checks-only-before-first-use.md), ADR-0142. The numbers
come from the project's earlier decision log, so they have gaps. Only the decisions the code
relies on are here. A record states the decision as it was taken; its dated amendments say what
changed since, and its `## Verification` names the tests that guard it today.

## Index

| ID | Status | Decision | Verification |
|---|---|---|---|
| [ADR-0022](0022-deploys-let-work-in-progress-finish.md) | Accepted | Deploys let work in progress finish | `tests/integration/deployment/test_deploy.py` |
| [ADR-0038](0038-one-exit-ip-per-site-in-the-hub.md) | Superseded by ADR-0154 | The Hub kept a site's users on different exit IPs | `tests/integration/session_manager/test_sessions.py` |
| [ADR-0042](0042-a-session-is-ready-only-when-its-site-accepts-it.md) | Accepted | A session is ready only when its site accepts it | `tests/unit/session_manager/test_resource_session.py`, `tests/unit/session_manager/test_resource_http.py` |
| [ADR-0081](0081-an-unknown-paid-outcome-blocks-nothing.md) | Accepted | An unknown paid outcome stays unknown and blocks nothing | `tests/integration/human_emulator/test_continue_unknown.py`, `tests/container/gateway_smoke.py` |
| [ADR-0118](0118-clients-exclude-routes-without-saying-why.md) | Accepted | Clients exclude routes without saying why | `tests/integration/test_route_contract.py`, `tests/integration/session_manager/test_sessions.py` |
| [ADR-0120](0120-solver-services-get-their-hosts-user-agent-and-page.md) | Accepted | A solver service gets its own hosts, our User-Agent and the challenge page | `tests/integration/human_emulator/test_capsolver.py`, `tests/unit/session_manager/test_resource_http.py`, `tests/integration/human_emulator/test_capzy.py` |
| [ADR-0121](0121-no-tor-for-freelancehunt-and-upwork.md) | Accepted | No Tor for Freelancehunt and Upwork | `tests/integration/session_manager/test_route_follow.py` |
| [ADR-0122](0122-rotating-exits-are-not-pinned.md) | Superseded by ADR-0157 | Routes of a service whose exit rotates are not pinned to their first IP | The route provider repository |
| [ADR-0124](0124-tor-is-its-own-provider-for-google.md) | Accepted | Tor is a provider of its own, for Google and not for the freelance sites | `tests/integration/session_manager/test_route_follow.py` |
| [ADR-0126](0126-clients-use-sessions-only-over-http.md) | Accepted | The session service is its own process, and clients use it only over HTTP | `tests/integration/session_manager/test_sessions.py`, `tests/integration/test_gateway.py` |
| [ADR-0128](0128-one-package-and-local-http-apis.md) | Accepted | One package of layers, and clients only over local HTTP APIs | `tests/integration/test_api.py`, `request_gateway/conventions.py`, `tests/integration/test_check.py` |
| [ADR-0131](0131-the-route-provider-stands-alone.md) | Superseded by ADR-0157 | The route provider stands alone for clients that need only a route | The route provider repository |
| [ADR-0132](0132-production-runs-from-its-own-checkout.md) | Accepted | Production runs from a checkout of its own, and a deploy is a separate step | `tests/integration/deployment/test_deploy.py` |
| [ADR-0142](0142-paid-route-checks-only-before-first-use.md) | Accepted | A route gets a check that may cost money only before its first use | `tests/integration/test_gateway.py`, `tests/integration/session_manager/test_route_follow.py`, `tests/integration/session_manager/test_sessions.py` |
| [ADR-0153](0153-one-route-provider-chooses-the-source.md) | Superseded by ADR-0157 | The route provider is one service, and it chooses the source | The route provider repository |
| [ADR-0154](0154-the-route-provider-holds-nothing.md) | Accepted | The route provider holds nothing; one IP per site is the session manager's rule | `tests/integration/session_manager/test_sessions.py`, `tests/integration/test_route_contract.py`, `tests/unit/pinggy/test_grants.py` |
| [ADR-0155](0155-the-route-provider-only-gathers-and-shows.md) | Accepted | The route provider only gathers and shows; providers send it their routes | `tests/integration/session_manager/test_route_follow.py`, `tests/integration/test_route_contract.py`, `tests/integration/pinggy/test_entry.py`, `request_gateway/conventions.py` |
| [ADR-0156](0156-the-services-send-opentelemetry-to-the-shared-collector.md) | Accepted | The services send OpenTelemetry to the shared collector | `tests/unit/shared/test_shared.py`, `tests/unit/test_telemetry.py`, `tests/unit/session_manager/test_telemetry.py`, `tests/integration/session_manager/test_sessions.py`, `tests/unit/session_manager/test_resolve_challenge.py`, `tests/unit/human_emulator/test_solvers.py` |
| [ADR-0157](0157-the-route-provider-is-another-repository.md) | Accepted | The route provider is another repository, used through its client package | `tests/integration/test_api.py`, `request_gateway/conventions.py`, `tests/integration/test_images.py`, `tests/integration/test_route_contract.py`, `tests/integration/deployment/test_deploy.py`, `tests/container/deploy_smoke.py` |
| [ADR-0158](0158-publish-original-response-fixtures.md) | Accepted | Publish original response fixtures | `tests/unit/test_fixture_publication.py`, `tests/unit/session_manager/test_fiverr_page.py`, `tests/unit/checkers/test_challenges.py`, `tests/integration/session_manager/test_resource_policies.py` |
| [ADR-0159](0159-consume-the-protection-sdk.md) | Accepted | Consume the protection SDK from its own package | `tests/integration/test_solver_contract.py`, `tests/integration/deployment/test_deploy.py`, `tests/integration/test_route_contract.py`, `tests/container/deploy_smoke.py` |
| [ADR-0160](0160-a-check-that-cannot-finish-sets-a-route-aside-briefly.md) | Accepted | A check the gateway cannot finish sets a route aside briefly | `tests/integration/session_manager/test_sessions.py` |

What no test covers yet is listed at the end of each record's `## Verification`.

## Rules

1. A new ADR starts from [0000-template.md](0000-template.md) as `NNNN-short-title.md`, takes the
   next number after the highest here, and gets a row above with the same title and status as
   the record. Code cites it as `D-NNN` with the same number.
2. Status is one of the template's values: `Proposed`, `Accepted`, `Deprecated`, or
   `Superseded by ADR-NNNN`.
3. A record may carry an append-only `## Amendments` section of dated entries. Each entry says
   what changed and why, in a few lines. Earlier text and entries are never rewritten; a later
   change adds a new entry.
4. A decision that is reversed or replaced gets a new ADR, marked `Supersedes ADR-NNNN`, and the
   old one becomes `Superseded by ADR-NNNN`.
5. A record stands on its own: it describes a change in words, not by an issue or pull request
   number, and links only to other records and to files in this repository.
6. `## Verification` names, in backticks, the tests or checks that fail when the decision is
   broken, and each of those tests names the decision in its docstring or its class's. An ADR
   without one stays `Proposed`. Every ADR is listed in this index, and every file its
   `## Verification` names exists.
