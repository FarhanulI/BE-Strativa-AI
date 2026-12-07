# Evidence record: T-027 LiteLLM provider adapter (T-008-B)

Template: [_template-evidence.md](_template-evidence.md). Rules: [sdd.md](../sdd.md) sections 6 and 10 to 11, [traceability.md](../traceability.md).

## Record

| Field | Value |
| --- | --- |
| Task | [T-027](../tasks/T-027-litellm-provider-adapter.md) |
| Date of execution | 2026-11-27 |
| Environment | Local Windows, Python 3.12.14. DB-free gate: no database. Database suite: local container `strativa-test-db` through `scripts/run_db_suite.sh`. Neon: not used. Real providers: not used (LiteLLM mocked, synthetic text only) |
| Commit | `2a4f2b7` plus uncommitted changes (adapter package, additive types in `provider.py`, three new test files, spec revision 12, CP-5, CP-6, docs) |
| Run by | Agent session; the database suite through the owner's `/run-db-suite all` |

## Commands

| # | Exact command | Exit code | Passed | Failed | Skipped | Errors |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `uv run --python 3.12 --no-sync python scripts/check.py` (checkpoint 3, before reviews) | 0 | 1865 | 0 | not reported | 0 |
| 2 | `bash scripts/run_db_suite.sh all` (checkpoint 4; script printed `cleanup done`) | not reported (the script printed no failure or error) | 309 | 0 | not reported | 0 |
| 3 | `uv run --python 3.12 --no-sync python scripts/check.py` (checkpoint 5, after review fixes) | 0 | 1875 | 0 | not reported | 0 |

Command 2 ran before the review fixes. The database tests do not import the adapter (AC-9 scan: no referrer), so it was not re-run. Ruff, ruff format and mypy were clean in commands 1 and 3.

## Review findings applied (checkpoint 5)

`ai-reviewer` and `architect-reviewer` found no blocker. Applied in scope: non-finite or huge embedding values now raise `bad_request`; duplicate embedding indexes raise `bad_request`; built-in `TimeoutError` and `ConnectionError` map to `timeout` and `connection_error`; the async, input and verbose LiteLLM switches are also turned off; the AC-4 and AC-9 architecture tests are stricter (relative imports, dynamic imports, `__all__` required); a stale docstring is corrected. 10 tests were added (1865 to 1875).

## Scope check (`git diff --stat`, tracked files, 2026-11-27)

`app/ai_platform/provider.py` (31 lines, additive types and docstring), `docs/decisions.md`, `docs/specs/ai-platform/spec.md` (CP-5, revision 12), `docs/tasks/README.md`, `docs/tasks/T-008-...md`, `docs/traceability.md`. New untracked: `app/ai_platform/adapters/` (the only new `app/` package), three test files, CP-5, CP-6, T-027, this record. No migration, no change to `ProviderClient`, the failure policy, the Router or the budget.

## Limits of this evidence

- INV-18: the log test replaces `litellm.acompletion`, so it proves the adapter itself does not log; LiteLLM's own logger and print paths are only covered by the switches being off (asserted as values), not by a real failure.
- The three commands report no skipped count and the database suite printed no exit code.
- The fresh-context audit (`spec-auditor`) returned no blocker and PARTIAL on criteria 2, 3, 5, 6 and 7 for the items above; real LiteLLM and Gemini behavior is unverified until T-008-E.

## Not run

- Real providers: `NOT RUN` (T-008-E, separate authorization).
- Whether Gemini counts thinking inside `max_output_tokens`: not verified; gates the catalog `verified` flag.
- Neon: `NOT RUN`.

## Requirements covered

Adapter-side parts only. AC-9 and AC-61 keep parts owned by later tasks.

| Requirement ID | Mapped tests | Clause covered | Result | Proposed status |
| --- | --- | --- | --- | --- |
| INV-1, AC-1 | `test_ai_platform_adapter_boundary.py` (litellm importer scan, now non-vacuous) | whole requirement | passed | Implemented (audit decides) |
| AC-53 | `test_litellm_provider_embeddings.py` | adapter part (wire format, 1024 length, int8 range) | passed | Implemented |
| AC-61 | `test_litellm_provider.py::test_ac61_sends_exactly_the_effective_output_cap` | adapter part | passed | Implemented |
| INV-12 | `test_litellm_provider_embeddings.py` (Perplexity only, no fallback) | adapter part | passed | Implemented |
