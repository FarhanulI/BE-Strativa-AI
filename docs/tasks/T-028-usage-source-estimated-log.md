# T-028: Log `usage_source="estimated"` in the orchestrator settlement path (CP-6)

- **Module and phase:** ai_platform, Phase 2 (follow-up to T-027; not part of T-008-C)
- **State:** Accepted (result review accepted by the owner 2026-11-28; implemented and evidenced as below; checkpoints 1 to 3 done; checkpoint 1 done 2026-11-28; made Ready by the owner 2026-11-28; plan approved as written; created 2026-11-28 after the owner approved CP-6)
- **Requirement IDs:**
  - Invariants: INV-14 (cost never undercounts; estimated units still settle and round up), INV-18 (no content in logs: ids and fixed codes only).
  - Acceptance criteria: AC-29 (a successful call's usage row carries units and the formula cost; the reported-units path must stay unchanged).
  - Spec text without an ID: section 12.1, the sentence applied by CP-6 in revision 13. No new requirement ID is created (rule 15); if the owner wants an AC for the flag, that is a later change proposal.
- **Specification references:** [AI Platform spec](../specs/ai-platform/spec.md) revision 13, section 12.1; [CP-6](../specs/ai-platform/change-proposals/CP-6-usage-estimation-ownership.md) (decisions D-1 and D-2); [orchestrator.py](../../app/ai_platform/orchestrator.py) lines 558 to 575 (settlement path); [estimator.py](../../app/ai_platform/estimator.py); [traceability.md](../traceability.md).
- **Dependencies:** CP-6 approved (2026-11-28, spec revision 13). T-027 is Implemented and unchanged; the adapter already returns `None` for an unreported unit. Local Postgres only through `/run-db-suite`. No Neon, no real provider.

## Objective
When a successful provider response reports no input or output units, the orchestrator already estimates them with `UnitEstimator` and settles the cost. Spec 12.1 now also requires a structured log record marking that estimate, and nothing emits it. Add the record so that an estimated attempt is distinguishable from a reported one in the logs.

## Scope
- In `app/ai_platform/orchestrator.py` only, in the settlement path after the units are chosen: when at least one of `input_units` or `output_units` came from the estimator, write one structured log record with the fixed code `usage_source="estimated"`.
- The record carries ids and fixed codes only: request id, usage record id, attempt number if available, and which unit was estimated (`input`, `output` or `both`). Never prompt text, completion text, key, exception text or counts derived from content beyond the integer units already settled.
- Use the module's existing logging approach (a fresh `structlog` bound logger per use, as in `budget_coordinator.py`), so log capture and later logging configuration both apply.
- A call whose units were all reported writes no such record (or, if the owner prefers a symmetric record, `usage_source="reported"`; default proposed: no record, as CP-6 asks only for the estimated flag).

## Non-goals
- No `usage_source` column, no migration, no new table or persistence (CP-6 D-1).
- No second estimator and no estimation in the adapter (CP-6 D-2). `UnitEstimator` is not changed.
- No change to cost computation, settlement amounts, the failure policy, the Router, the breaker or the adapter.
- No change to a failed call: a failure without reported units still settles at 0.
- No change to T-008-C or to the async path.

## Implementation expectations
- Expected: one small helper or a few lines in `orchestrator.py`, one new test file or additions to `tests/db/test_orchestrator_run_success.py`, and the traceability notes. No other `app/` file.
- Tests first (red), then the code.

## Required tests
- Provider reports both units: no estimated record; settled units equal the reported ones.
- Provider reports no input units: one record `usage_source="estimated"` naming `input`; the output units stay as reported; settled cost uses the estimate (round up, INV-14).
- Provider reports no output units, and neither unit: records name `output` and `both`.
- A failed call without usage: settles at 0, and no estimated record is written.
- INV-18: with a sentinel in the prompt and the completion, the captured log output (`structlog.testing.capture_logs`) and `caplog` never contain it, and the record's keys are exactly the fixed set.
- Reported and estimated attempts are distinguishable in the captured logs.

## Verification requirements
- DB-free gate (`scripts/check.py`): exit code and counts recorded.
- The tests that need the database through `/run-db-suite all` only, run by the owner; expected no regression from 309 passed plus the new DB tests.
- Evidence record in `docs/reports/` with exact commands, exit codes, counts, environment and date; `NOT RUN` where not executed.
- Review tier: the strictest that applies. The task changes orchestrator behavior in the AI Platform but no migration, contract, authentication, dependency or AI target; plan approval is required, and the result review is at milestone end unless the owner asks for it earlier. A fresh-context `spec-auditor` runs before `Verified`.

## Acceptance criteria
1. The six required tests pass, each naming its requirement ID or spec section in its docstring.
2. Only `app/ai_platform/orchestrator.py` changes under `app/`; `git diff --stat` is recorded.
3. No migration, no environment variable, no new dependency, no change to the adapter, the estimator or the approved spec.
4. Settlement amounts and the existing tests are unchanged (no regression from the recorded counts).
5. The traceability notes for INV-14, INV-18 and AC-29 mention the flag; nothing is marked `Verified` without the evidence record and the audit.

## Evidence
### Checkpoint 1 record (2026-11-28, tests first, no `app/` change)
- **Discovery (read-only):** the settlement path is `orchestrator.py` lines 558 to 575: `input_units` and `output_units` are taken from the response, or from `self._estimator` when the response reports `None`. There is no logger in `orchestrator.py` today; `budget_coordinator.py` uses a fresh `structlog.get_logger(...)` per use. `FakeAiProvider` can script `None` units (`ScriptedResponse.ok(..., input_units=None)`), and `structlog.testing.capture_logs` is already used by T-024 tests.
- **Written:** `tests/db/test_orchestrator_run_usage_source.py`, 7 tests (DB marker): reported usage writes no record; the three missing-unit cases (input, output, both) settle the estimate rounded up and write exactly one record; a failed call without usage settles at 0 with no record; INV-18 sentinel and exact key set; reported and estimated attempts are distinguishable. `app/` is unchanged.
- **Record shape pinned by the tests (decision D-A below, to confirm):** event `ai_platform.usage_estimated` with `usage_source="estimated"`, `estimated_units` (`input`, `output` or `both`), `request_id`, `usage_record_id`, plus the `event` and `log_level` keys structlog adds.
- **Checks run (local, 2026-11-28):** `ruff format`, `ruff check` and `mypy` on the new file: clean. `pytest --collect-only -m db`: 7 tests collected. The 7 tests have **not been executed**: they need `/run-db-suite all`, which the owner runs. Expected before the code: the three missing-unit tests and the INV-18 and distinguishable tests fail (no record emitted); the reported-usage and failed-call tests already pass.
- **Remaining:** the owner confirms D-A and runs `/run-db-suite all` to see the red state; then the code (a few lines in `orchestrator.py`), the run again for green, traceability notes, the evidence record and `spec-auditor`.


### Checkpoint 2 record (2026-11-28, code)
- **D-A accepted by the owner** as proposed (event `ai_platform.usage_estimated`; fields `usage_source`, `estimated_units`, `request_id`, `usage_record_id`; no attempt number).
- **Code:** only `app/ai_platform/orchestrator.py` (+36 lines): `import structlog`, helper `_log_estimated_usage` (fresh bound logger, no record when all units reported), one call after the units are chosen in `_call_and_settle`, and a `request_id` parameter passed from `_attempt`. No settlement, cost or failure-path change.
- **Checks (local):** `ruff format` and `ruff check` clean. Single-file `mypy` hit a package-path error unrelated to the change; the DB-free gate `scripts/check.py` gave 1871 passed, 316 deselected, 4 errors (all `tests/redis_integration`, Redis not running). The 7 T-028 DB tests: **NOT RUN**, need `/run-db-suite all` by the owner.
- **Remaining:** owner runs `/run-db-suite all` (expect green: 309 plus 7), traceability notes, evidence record, `spec-auditor`.

### Checkpoint 3 record (2026-11-28, verification)
- **Owner `/run-db-suite all`** (first attempt exit 3, Docker not running; second run, Redis not running): 313 passed, 0 failed, 3 errors (`tests/db/test_outbox_relay_redis.py`, Redis not reachable, unrelated). **Final run with Redis up: 316 passed, 0 failed, 0 errors, `cleanup done`.** The 7 T-028 tests passed.
- **DB-free gate** re-run: exit 1, 1871 passed, 4 errors (Redis integration only). `mypy` clean (40 files). `ruff` clean.
- **Evidence record:** [2026-11-28-T-028-usage-source-estimated-log.md](../reports/2026-11-28-T-028-usage-source-estimated-log.md). Traceability notes for INV-14, INV-18 and AC-29 added; nothing set to `Verified`.
- **`spec-auditor`:** no FAIL; PARTIAL items were missing raw evidence, now recorded. Redis-dependent tests could not run, so the gate exit stays 1 until Redis is up.

### Verification record (sdd-verify, 2026-11-28)
- **DB-free gate** with Redis up, exit code captured: exit 0, 1875 passed, 0 errors.
- **Database suite** (owner run): 316 passed, 0 failed, 0 errors, local Postgres and local Redis; exit code not captured.
- **Statuses:** the T-028 flag is covered by 7 passing tests. INV-14 and INV-18 stay `Implemented` (their rows are `partial`; this task covers only the estimated log record). AC-29 stays `Verified` (T-011) with the T-028 regression run added as evidence.
- **Task stays `Implemented`:** rule 6 needs every required requirement `Verified`, and INV-14 and INV-18 are not. Also missing: the owner's result review, and the DB suite exit code (re-run `/run-db-suite all` and read the exit code if needed).

## Decision for the owner (raised at checkpoint 1)
- **D-A. Record shape.** The task says "ids and fixed codes" but not the field names. Proposed and pinned by the tests: event `ai_platform.usage_estimated`; fields `usage_source`, `estimated_units`, `request_id`, `usage_record_id`. Default proposed: this shape. Attempt number is left out (the usage record id identifies the attempt).

## Review and approval
Made `Ready` by the owner on 2026-11-28 ("Make T-028 Ready and approve the plan"). The plan is approved as written, including the default that a call whose units were all reported writes no record. Result review at milestone end unless the owner asks earlier; a fresh-context `spec-auditor` runs before `Verified`.

Result review accepted by the owner on 2026-11-28 ("Accept T-028 result review"). The task stays below `Verified` because INV-14 and INV-18 are partial rows; see the verification record.
