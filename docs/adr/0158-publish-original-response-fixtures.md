# ADR-0158: Publish original response fixtures

- **Status:** Accepted
- **Date:** 2027-01-01
- **Decided by:** The owner, publication-safety follow-up

## Context

Tests shipped captured third-party HTML whose redistribution rights and personal-data
boundary were not established. Classifiers require a few structural signals, not a copy
of a site's pages. Large-body coverage can construct padding in memory.

## Decision

Store only small, original, uncompressed HTML examples with an explicit provenance
marker. Record each example's contract in `tests/fixtures/README.md`. Keep status and
late-marker regressions intact. Do not rewrite published history as part of this change.

## Alternatives

Keeping captures or merely compressing them retains the publication uncertainty.
Removing the tests would lose hard-block, no-challenge and large-body regressions.

## Consequences

Published examples no longer carry captured scripts or profiles. Synthetic shapes prove
the named regressions, not current compatibility with a live site's changing page.

## Verification

- `tests/unit/test_fixture_publication.py` — publication boundary and negative cases.
- `tests/unit/session_manager/test_fiverr_page.py` — full-body and late-marker coverage.
- `tests/unit/checkers/test_challenges.py` — Google gate classification.
- `tests/integration/session_manager/test_resource_policies.py` — hard-block classification.
