# ADR-0081: An unknown paid outcome stays unknown and blocks nothing

- **Status:** Accepted
- **Date:** 2026-11-25
- **Decided by:** the maintainer
- **Cited as:** `D-081`; the audit record of each preserved attempt carries `decision: D-081`

## Context

A paid CAPTCHA task can end without a known outcome: the reply to its submission is lost, or the
process dies after the POST. The solver used to stop every new task until such an outcome was
settled. A few old tasks of one service, and one submission that never got a task id, stopped two
services for good.

## Decision

- Under the slot's OS lock, the unfinished receipt is preserved byte for byte, with an audit
  record, in `unknown-outcomes/<slot>-<sha256>/`
  (`request_gateway/human_emulator/tasks/abandoned.py`). Then a new, independent task may use the
  slot.
- The old attempt stays unknown. It is never marked failed, unpaid, paid or ready, and it is not
  polled as a condition for new work. No one has to settle it by hand.
- The old POST is never sent again, and the old cookies and User-Agent never go to a new route.
- A slot's live owner is whoever holds its OS lock, not whoever wrote its file. A slot whose
  receipt cannot be preserved is not reused; another slot is taken. Without a usable slot, nothing
  is sent.
- The limit of four parallel tasks per service, one POST per attempt and the retries of a GET
  inside the attempt's deadline stay as they were.

## Alternatives

- Wait until every unknown outcome is settled: one lost reply stops the service.
- Poll the service for the old task before each new one: the same stop, plus calls to a service
  that may never answer.

## Consequences

- **Pros:** one lost reply no longer stops the solver.
- **Costs:** the service may have done, and charged for, the old task. That is accepted. The
  preserved records are not removed by this code.

## Amendments

- **2026-11-27:** CaptchaAI may run five tasks at once, the number its plan reports; the other
  services keep four. The limits are in `request_gateway/human_emulator/tasks/slots.py`.

## Verification

- `tests/integration/human_emulator/test_continue_unknown.py` — `ContinuationTests`
- `tests/container/gateway_smoke.py` — interrupted receipts survive a container replacement and are
  kept as unknown, without a replay
