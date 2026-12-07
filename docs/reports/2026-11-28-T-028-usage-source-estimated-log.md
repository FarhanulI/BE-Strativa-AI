# Evidence record: T-028 usage_source estimated log (CP-6)

Template: [_template-evidence.md](_template-evidence.md). Rules: [sdd.md](../sdd.md) sections 6 and 10 to 11, [traceability.md](../traceability.md).

## Record

| Field | Value |
| --- | --- |
| Task | [T-028](../tasks/T-028-usage-source-estimated-log.md) |
| Date of execution | 2026-11-28 |
| Environment | Local Windows, Python 3.12.14. Database suite: local container `strativa-test-db` through `scripts/run_db_suite.sh`. Neon and real providers: not used |
| Commit | Uncommitted working tree on `feat/Ai-platform` |
| Run by | Agent session; database suite through the owner's `/run-db-suite all` |

## Commands

| # | Exact command | Exit code | Passed | Failed | Skipped | Errors |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `ruff format` and `ruff check` on `app/ai_platform/orchestrator.py` | 0 | n/a | n/a | n/a | 0 |
| 2 | `python scripts/check.py` (re-run after the audit, exit code captured) | 1 (caused only by the 4 Redis errors) | 1871 | 0 | 316 deselected | 4 (`tests/redis_integration`, Redis not running) |
| 3 | `bash scripts/run_db_suite.sh all` (final run, Redis container `redis-dev` started by the owner's request; printed `cleanup done`) | not captured (output piped through `tail`; the run ended `316 passed` with no failure or error) | 316 | 0 | 1875 deselected | 0 |
| 3a | `bash scripts/run_db_suite.sh all` (earlier run, Redis not running) | 1 | 313 | 0 | 1875 deselected | 3 (`tests/db/test_outbox_relay_redis.py`, Redis not reachable) |
| 6 | `python scripts/check.py` (verification run, Redis up, exit code captured) | 0 | 1875 | 0 | 316 deselected | 0 |
| 4 | `mypy` (configured invocation, as in `scripts/check.py`; re-run after the audit) | 0 | n/a | n/a | n/a | `Success: no issues found in 40 source files` |
| 5 | `mypy app/ai_platform/orchestrator.py` (single file, first attempt) | 2 | n/a | n/a | n/a | package-path error from the invocation form; superseded by row 4 |

An earlier run of `/run-db-suite all` exited 3 (Docker not running) and ran nothing.

## Result

- The 7 tests in `tests/db/test_orchestrator_run_usage_source.py` passed (reported path writes no record; input, output and both estimated cases settle rounded up and write one record; failed call settles at 0 with no record; INV-18 sentinel and exact key set; reported and estimated distinguishable).
- No regression: 316 passed, 0 failed, 0 errors in the final run (309 earlier plus the 7 T-028 tests). The 3 errors in the earlier run were the Redis relay tests, an environment condition cleared once Redis was running.
- `git diff --stat -- app` output: ` app/ai_platform/orchestrator.py | 36 ++++++++++++++++++++++++++++++++++++` / ` 1 file changed, 36 insertions(+)`. No migration, variable, dependency, adapter, estimator or spec change.
- Red state before the code: NOT RUN (the owner ran the suite only after the code landed).

## Audit

`spec-auditor` (fresh context, 2026-11-28): no FAIL. Criterion 5 and all six required tests PASS; criteria 1 to 4 PARTIAL only for missing raw evidence, now added (diff stat, gate exit code, full mypy). The auditor could not read spec 12.1 or CP-6 text directly and could not run git. Open note: a log line is emitted before settlement, so an attempt that later fails to settle still leaves one; the task does not address this and no change was made.
