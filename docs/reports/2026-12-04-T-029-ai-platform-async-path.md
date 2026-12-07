# Evidence record: T-029 AI Platform async path (T-008-C)

Template: [_template-evidence.md](_template-evidence.md). Rules: [sdd.md](../sdd.md) sections 6 and 10 to 11, [traceability.md](../traceability.md).

## Record

| Field | Value |
| --- | --- |
| Task | [T-029](../tasks/T-029-ai-platform-async-path.md) |
| Date of execution | 2026-12-04 (checkpoint 2 runs: 2026-12-02 and 2026-12-03, listed in the task file) |
| Environment | Local Windows, Python 3.12. Database suite: local Postgres container through `scripts/run_db_suite.sh` (`APP_ENV=test`). Redis: container `redis-dev` running (seen with `docker ps` at the time of the gate run in row 1). Fake provider only. Neon, real provider and real key: not used |
| Commit | `8b367f4` (checkpoint 3 code) on top of `371e299`. The working tree was clean when the gate in row 1 ran. The database runs in rows 3 and 4 ran on the working tree before the owner committed it; the agent made no edit between those runs and the commit |
| Run by | Agent session for the gate, `ruff` and `mypy`. The database suite ran through the project script (`/run-db-suite all`) |

## Commands

| # | Exact command | Exit code | Passed | Failed | Skipped | Errors |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `python scripts/check.py` (exit code captured) | 0 | 1875 | 0 | not reported (363 deselected) | 0 |
| 2 | `ruff check app tests`, then `mypy` (configured invocation) | 0 and 0 | n/a | n/a | n/a | `All checks passed!`; `Success: no issues found in 42 source files` |
| 3 | `bash scripts/run_db_suite.sh all` (first run with the checkpoint 3 code; printed `cleanup done`) | 0 | 363 | 0 | 0 (1875 deselected) | 0 |
| 4 | `bash scripts/run_db_suite.sh all` (repeat after the comment-only change; printed `cleanup done`) | 0 | 363 | 0 | 0 (1875 deselected) | 0 |
| 5 | `bash scripts/run_db_suite.sh all` (red state, checkpoint 3 tests before the code, 2026-12-04) | 1 | 339 | 24 | 0 (1875 deselected) | 0 |
| 6 | `bash scripts/run_db_suite.sh all` (checkpoint 2, after the fence fix, 2026-12-03) | 0 | 338 | 0 | 0 (1875 deselected) | 0 |

Row 5 is the red state the checkpoint 3 tests were written against: the 24 failures were all in the new files (`test_ai_platform_jobs.py`, `test_ai_platform_reaper.py`, `test_orchestrator_heartbeat.py`) because the code did not exist. The checkpoint 1 red state (before `submit`) was `NOT RUN` at the owner's request; the checkpoint 2 red state (15 failed, 323 passed, 2026-12-02) is in the task file.

## Requirements covered

All rows are local Postgres, fake provider, `FakeClock`. Test paths are under `tests/db/`.

| Requirement ID | Mapped tests that ran (file::name) | Clause covered | Result | Proposed status |
| --- | --- | --- | --- | --- |
| INV-16 | `test_orchestrator_execute_request.py::test_a_redelivered_job_is_a_no_op_without_a_second_call`, `::test_a_job_racing_a_live_lease_returns_without_effect`, `::test_execution_ends_succeeded_with_one_completion_event`<br>`test_ai_platform_jobs.py::test_the_registered_handler_runs_the_request_once` | A request ends once; a redelivery and a job racing a live lease do nothing; one completion event | passed | Implemented: not Verified until the independent audit |
| INV-28 | `test_orchestrator_execute_request.py::test_a_stale_workers_heartbeat_affects_nothing`, `::test_a_fenced_worker_changes_nothing_and_the_new_claim_completes_once`<br>`test_orchestrator_heartbeat.py::test_a_lost_lease_cancels_the_provider_call_and_changes_nothing`<br>`test_ai_platform_reaper.py::test_the_failing_update_cannot_overwrite_a_newer_claim` | A stale worker (same or another identity) cannot heartbeat, reserve, settle or complete; its provider call is cancelled; the reaper's failing update cannot overwrite a newer claim | passed | Implemented: not Verified until the audit |
| AC-39 | `test_orchestrator_submit.py::test_submit_persists_the_queued_row_and_one_event`, `::test_replay_with_the_same_key_and_fingerprint_returns_the_same_request`, `::test_the_same_key_with_another_fingerprint_or_label_raises_conflict`, `::test_two_submits_with_different_keys_make_two_requests`, `::test_two_run_calls_with_identical_input_stay_separate`<br>`test_ai_platform_jobs.py::test_a_queued_event_enqueues_exactly_one_job_even_when_delivered_twice`, `::test_the_job_metadata_continues_the_originating_request`, `::test_the_consumer_name_and_job_type_are_the_specified_ones` | `submit`, idempotency and conflict, the consumer enqueues one job on a double delivery | passed. The consumer is tested with a recording queue, not the real Redis queue | Implemented |
| AC-40 | `test_orchestrator_submit.py::test_a_budget_below_the_cheapest_estimate_refuses_submit_cleanly`, `::test_a_replay_of_an_existing_key_skips_the_pre_check`, `::test_a_non_budget_router_outcome_does_not_block_submit`<br>`test_orchestrator_execute_request.py::test_a_budget_consumed_after_submit_ends_the_request_budget_exceeded` | Refusal leaves no row, event or reservation; replay skips the check; budget gone by execution ends `budget_exceeded` | passed. The "enough budget is accepted" case is covered by the other submit tests, not by a test of its own | Implemented |
| AC-41 | `test_orchestrator_execute_request.py::test_execution_ends_succeeded_with_one_completion_event`, `::test_a_redelivered_job_is_a_no_op_without_a_second_call`, `::test_a_job_racing_a_live_lease_returns_without_effect`, `::test_invalid_output_ends_failed_with_one_failure_event`<br>`test_ai_platform_jobs.py::test_the_registered_handler_runs_the_request_once`, `::test_an_infrastructure_error_propagates_so_the_queue_applies_its_retry_policy`, `::test_a_payload_without_a_valid_request_id_is_rejected` | Terminal state and one completion event; redelivery is a no-op with no second provider call; infrastructure errors raise | passed | Implemented |
| AC-42 | `test_orchestrator_execute_request.py::test_the_claim_sets_a_180_second_lease_and_epoch_one`, `::test_a_heartbeat_extends_the_lease_and_a_lapsed_lease_can_be_claimed`<br>`test_orchestrator_heartbeat.py::test_a_heartbeat_extends_the_lease_while_the_call_is_in_flight`, `::test_no_heartbeat_is_sent_before_the_interval_has_passed`, `::test_the_heartbeat_stops_when_the_execution_ends`<br>`test_ai_platform_reaper.py::test_a_lapsed_lease_is_re_enqueued_only_after_it_has_been_dead_for_180_seconds`, `::test_after_five_attempts_a_lapsed_lease_fails_with_execution_abandoned`, `::test_a_queued_request_older_than_five_minutes_is_re_enqueued` | Claim, 60 s heartbeat from the injected clock, second claim gets epoch 2, reaper re-enqueue and failure after 5 attempts. The reaper handler is called directly, there is no cron CLI (T-008-D) | passed | Implemented |
| AC-43 | `test_orchestrator_execute_request.py::test_a_stale_workers_heartbeat_affects_nothing`, `::test_a_fenced_worker_changes_nothing_and_the_new_claim_completes_once`<br>`test_orchestrator_heartbeat.py::test_a_lost_lease_cancels_the_provider_call_and_changes_nothing`<br>`test_ai_platform_reaper.py::test_a_stale_async_reservation_is_abandoned_at_its_estimate` | Zero rows for stale heartbeat, reservation, settlement and completion (same identity too); A cancels its call; one terminal state; the reaper abandons A's record at 360 s | passed | Implemented |
| AC-44 | `test_orchestrator_execute_request.py::test_missing_credentials_end_the_request_without_a_reservation_or_a_call`<br>`test_ai_platform_jobs.py::test_a_missing_credential_returns_normally_so_the_queue_never_retries` | `provider_not_configured`, one failure event, normal return, no reservation, call or usage row | passed. Nothing on `jobs:dead` and "no `max_attempts` consumed" follow from the normal return and were not tested against the real Redis queue | Implemented |
| AC-45 | `test_ai_platform_reaper.py::test_a_sync_request_stuck_for_420_seconds_is_failed_and_its_record_abandoned` (reaper clause), plus the sync-path tests already mapped | 419 s versus 421 s, record abandoned at its estimate, request `failed` `execution_abandoned`, no event | passed. `embed_texts` clause remains with its own task | Implemented (partial row stays partial) |
| AC-58 | `test_ai_platform_lock_order.py::test_concurrent_settlements_abandons_and_refusals_never_deadlock`<br>`test_ai_platform_reaper.py::test_two_concurrent_runs_abandon_the_record_once` | Fenced settlements, abandons and budget refusals over repeated rounds: no exception, each record settled or abandoned once, budget row equals its usage records | passed | Implemented |
| INV-18 to INV-20 (added coverage only) | `test_ai_platform_jobs.py::test_no_content_reaches_logs_events_or_job_payloads` (four cases)<br>`test_orchestrator_execute_request.py::test_no_content_reaches_logs_events_or_error_codes` | Sentinel never in logs, events, job payloads or error codes; no `token`-named key | passed | Rows left as they are; this adds async-path coverage |

## Failures

None in the final runs (rows 3 and 4). The 24 failures of row 5 and the 15 of the checkpoint 2 red run were the intended red state (missing code, plus three test defects fixed on 2026-12-02: `provider.calls` is a tuple).

## Not run

| Item | Reason |
| --- | --- |
| Checkpoint 1 red state (before `submit`) | `NOT RUN`: the owner asked to continue straight to the code |
| `submit`, claim and handler against the real Redis `JobQueue` (end to end through the relay and a real consumer) | `NOT RUN`: the tests use a recording queue. The Redis integration tests in `scripts/check.py` ran and passed (row 1) but do not cover these handlers |
| `jobs:dead` and `max_attempts` for a missing key (AC-44, real queue) | `NOT RUN`: follows from the handler returning normally; not exercised with the real queue |
| Reaper through the cron CLI (`python -m app.ai_platform.cron`) | Out of scope: T-008-D |
| Neon, real provider | Out of scope for this task |

## Notes

- `git diff --stat 371e299~1 HEAD -- app`: 5 files changed, 1333 insertions, 11 deletions (`budget_coordinator.py` 20, `jobs.py` 134, `orchestrator.py` 404, `reaper.py` 192, `request_repository.py` 594). No migration, environment variable, dependency, adapter, estimator, Router or breaker change. The sync `run` path calls the coordinator exactly as before (the `fence` argument is passed only inside an async execution).
- One existing test changed: `tests/unit/ai_platform/test_budget_coordinator_logic.py::test_public_methods_take_no_free_text_parameters` allow-list gained `fence` (an id-bearing typed object). Settlement amounts and every earlier test are unchanged.
- `budget_coordinator.py` has an old `ruff format` difference that is not from this change and was left as is.
- Known gap: a broken payload or a `validate_run` fault at execution ends the request `execution_abandoned` and re-raises, instead of a specific code.
- The three `provider.calls == []` assertions fixed on 2026-12-02 were test defects, not code defects.

## Follow-up F1 addendum (2026-12-05)

The independent reviews of 2026-12-04 found the consumer unwired and several gaps; follow-up F1 adds the event-type guard, `register_event_handlers` and a real-`EventWorker` test. The rows above are unchanged history. New runs (local Windows, Python 3.12, local Postgres container and `redis-dev`, `APP_ENV=test`, fake provider; Neon, real provider and real key not used):

| # | Exact command | Exit code | Passed | Failed | Notes |
| --- | --- | --- | --- | --- | --- |
| F1-1 | `bash scripts/run_db_suite.sh all` (red state, new tests before the code) | 1 | 363 | 3 | the 3 new tests; 1875 deselected; `cleanup done` |
| F1-2 | `bash scripts/run_db_suite.sh tests/db/test_ai_platform_event_worker_redis.py` (red state after fixing a test defect in the relay clock) | 1 | 0 | 1 | `register_event_handlers` missing |
| F1-3 | `python scripts/check.py` | 0 | 1875 | 0 | 366 deselected |
| F1-4 | `ruff check app tests`, then `mypy` | 0 and 0 | n/a | n/a | clean, 42 source files |
| F1-5 | `bash scripts/run_db_suite.sh all` (after the code) | 0 | 366 | 0 | 1875 deselected; `cleanup done` |

Requirement: AC-39 (consumer clause) now also has `test_ai_platform_event_worker_redis.py::test_the_real_event_worker_enqueues_one_job_and_ignores_a_redelivery`, `test_ai_platform_jobs.py::test_an_event_of_another_type_enqueues_nothing` and `::test_register_event_handlers_maps_the_queued_event_to_its_handler`. Status stays `Implemented` with a partial note: no worker process starts this consumer yet (deferred by the owner).

Not run in F1: an independent audit of F1; any worker process or composition root (does not exist); `get_status`, `get_output` and the code fixes (follow-ups F2 and F3). These stay on the Not run list above.

## Follow-up F2 addendum (2026-12-07)

F2 adds `get_status` and `get_output` (spec 5.2, section 15). Same environment as F1 (local Windows, local Postgres container and `redis-dev`, `APP_ENV=test`, fake provider; Neon, real provider and real key not used).

| # | Exact command | Exit code | Passed | Failed / errors | Notes |
| --- | --- | --- | --- | --- | --- |
| F2-1 | `bash scripts/run_db_suite.sh all` (red state, tests before the code) | NOT RUN | n/a | n/a | Docker was stopped (exit 3 on the first attempt); the agent does not start Docker |
| F2-2 | `bash scripts/run_db_suite.sh all` (code in place, `redis-dev` stopped) | 1 | 375 | 4 errors | the 4 are `RedisTestTargetError`, Redis unreachable; the 13 new tests passed |
| F2-3 | `bash scripts/run_db_suite.sh all` (after `docker start redis-dev`) | 0 | 379 | 0 | 1875 deselected; `cleanup done` |
| F2-4 | `python scripts/check.py` | 0 | 1875 | 0 | 379 deselected |
| F2-5 | `ruff check app tests`, then `mypy` | 0 and 0 | n/a | n/a | clean, 42 source files |

New tests: `tests/db/test_orchestrator_read.py`, 13 test functions (14 runs). Status stays `Implemented`; no independent audit has run.

## Review

| Step | State |
| --- | --- |
| Independent audit (sdd.md section 11) | `NOT RUN` (checkpoint 5: `ai-reviewer`, `architect-reviewer`, fresh-context `spec-auditor`) |
| Owner review | Not requested |
