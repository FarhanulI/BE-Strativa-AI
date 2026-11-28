# CP-6: Who estimates missing usage, and the `usage_source` flag (change proposal for the AI Platform spec)

- **Status:** Approved by the owner 2026-11-28 (log only, D-1; separate task, D-2). Applied as spec revision 13: one sentence in section 12.1. Requested by the owner on 2026-11-27 after T-027 confirmed that the adapter reports missing usage as `None`. The implementation is task [T-028](../../../tasks/T-028-usage-source-estimated-log.md).
- **Raised by:** checkpoint 2 of task [T-027](../../../tasks/T-027-litellm-provider-adapter.md).
- **Spec revision it amends:** revision 12; applied as revision 13. Section 12.1 only, and possibly section 12.3 (logging).
- **Rule:** SDD rules 4 and 15.

## Why

Section 12.1 says: "If a successful response has no usage, the adapter falls back to LiteLLM's counter on the request and response and flags this in the structured log with `usage_source="estimated"`."

The code does something different, and the difference is deliberate:
- The orchestrator already estimates when a successful response reports no input or output units ([orchestrator.py:561-570](../../../../app/ai_platform/orchestrator.py#L561-L570)), with its own `UnitEstimator`, before cost is computed and settled. A failed call without usage costs 0 (the same section's cost table).
- The adapter returns `None` for a unit the provider did not report ([litellm_provider.py](../../../../app/ai_platform/adapters/litellm_provider.py)). It cannot log (INV-18; an architecture test forbids any logging call in the adapter package), and an estimate made in the adapter would be indistinguishable from a reported value, which loses the reported-versus-estimated distinction.
- Using LiteLLM's counter in the adapter would add a second estimator beside `estimator.py`, so the reserved estimate and the settled estimate could disagree.
- Nothing under `app/` emits `usage_source` today (a search of `app/ai_platform/` finds no match), so the flag in the spec is currently unimplemented.

## Proposed text (applied in revision 13)

Replace the sentence in 12.1 with:

> Units come from the provider response and are mapped to `input_units` and `output_units` at the adapter boundary. A unit the provider did not report is `None`; the adapter never estimates. If a successful response has no usage for a unit, the orchestrator estimates it with the module's `UnitEstimator` (the same estimator that sizes the reservation) and records `usage_source="estimated"` for that attempt in the structured log (ids and codes only, INV-18). A failed call without usage settles at 0.

Persisting the flag on `ai_usage_records` is not proposed: the owner chose log only (D-1 below).

## Owner decisions

Recorded 2026-11-28 from the owner's instruction. They answer the two owner questions raised in the first draft. The owner then approved CP-6 on 2026-11-28 and it was applied as revision 13.

**D-1: usage source persistence. Log only.**
- Record `usage_source="estimated"` in the structured log when the orchestrator estimates missing usage.
- Do not persist `usage_source` on `ai_usage_records`. No column, no migration, no additional database state or persistence logic.
- Logs carry ids and fixed codes only (INV-18). Never prompts, completions, API keys or other sensitive content.
- Rationale: the need is observability, not historical analytics. Persistence can be proposed separately if billing or analytics later justify it.

**D-2: implementation task. A separate small task after CP-6 is approved. Not folded into T-008-C.**
- The task implements the `usage_source="estimated"` structured log in the orchestrator's settlement path.
- It includes unit or database tests that fit the actual implementation, and checks that:
  - provider-reported usage stays distinguishable from orchestrator-estimated usage;
  - a failed call without usage still settles at 0.
- It stays inside the existing `UnitEstimator` design: no second estimator, and no estimation moved into the adapter.
- Rationale: usage estimation and observability are separate from the asynchronous job lifecycle. A separate task has its own scope, tests, review and traceability, and T-008-C stays focused on async execution.
- Not created yet. It is created only after the owner approves CP-6.

## Still open

- The log flag is not implemented yet. Until task T-028 is done, the spec states it and the code does not emit it (a recorded gap, not a conflict).

## Impact

- **Requirements:** no ID is reused or renumbered. AC-3 and AC-9 (the `run` path) keep their meaning. A test for the flag would be new and would be named under the task that adds it.
- **Code:** none until approved. The follow-up is a few lines in the orchestrator's settlement path plus one DB or unit test.
- **T-027:** unchanged. T-027 already returns `None` (owner decision 2026-11-27, Option 1).
- **Configuration, events, data:** none (log only, D-1). No migration and no `.env` change.
- **Privacy:** the flag carries a fixed word, never content.
