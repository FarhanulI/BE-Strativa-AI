# T-027: LiteLLM provider adapter behind the AI Router (T-008-B)

- **Module and phase:** ai_platform, Phase 2 (sub-task B of [T-008](T-008-ai-platform-remaining-verification.md))
- **State:** Implemented (awaiting owner result review; nothing Verified)
- **Requirement IDs:** all exist in the spec and the traceability matrix.
  - Invariants: INV-1 (only `app/ai_platform/` imports `litellm`), INV-3 (provider and model identifiers only in the catalog, the adapter and the configuration), INV-4 (every provider call follows a Router decision; adapter clause), INV-12 (no embedding fallback), INV-24 (no tools, no content outside the call; adapter clause), INV-18 (no content in logs or errors; LiteLLM message logging and callbacks off).
  - Acceptance criteria: AC-1 (litellm import scan; the scan allows only `app/ai_platform/adapters/`), AC-2 and AC-9 (adapter clauses that wait for an adapter file), AC-53 (embedding wire-format clause, adapter side only), AC-61 (adapter part: the adapter sends exactly `effective_max_output_units`).
  - Decisions the code must follow: D-20 (the `EMBED_TEXT` candidate is the single pinned model, no fallback; the T-008 label "D-20 deadlines" is a mislabel, the call timeout is `ProviderGenerationRequest.timeout_seconds`), D-21 (Perplexity `pplx-embed-v1-0.6b` at 1024 dimensions), D-22 (keys passed explicitly), D-25 (`json_schema` or `json_mode` response format), D-26 and D-31 (output cap), D-27 (synthetic text only), D-35 (breaker denial is the orchestrator's, not the adapter's).
  - Spec sections without an ID: 5.3 (embedding wire format), 10.3 (error classification table, `num_retries=0`), 11 and 11.1 (provider boundary, no tools), 12.1 (units), 12.3 (logging), 20.4 (verified inputs).
- **Specification references:** [AI Platform spec](../specs/ai-platform/spec.md) sections 5.3, 5.5, 10.1 to 10.5, 11, 12.1, 12.2, 17.1, 17.2, 17.5, 19 (OQ-3), 20.1 and 20.4; [traceability.md](../traceability.md); [T-017](T-017-litellm-dependency.md) (pin `litellm==1.109.1`); [T-018](T-018-model-catalog-verification.md) (catalog); [architecture test](../../tests/unit/architecture/test_ai_platform_litellm_boundary.py) (allows only `app/ai_platform/adapters/`).
- **Dependencies:**
  - T-017 and T-018 Accepted. T-011 (the orchestrator and `ProviderClient` boundary) Accepted. T-008 Ready.
  - Owner decisions D-A to D-D below. D-C needs a spec change proposal (OQ-3) before the adapter sets a reasoning budget.
  - No key, no network and no paid call is needed. Real-provider calls belong to T-008-E and need separate authorization (spec 17.6, INV-27, spend cap 20 USD total).

## Objective
Give the AI Platform one real implementation of the existing `ProviderClient` boundary, built on LiteLLM and living only in `app/ai_platform/adapters/`, so that the Router's choices can reach Gemini (generation) and Perplexity (embeddings) later. The adapter maps LiteLLM request and response shapes, usage fields and exceptions onto the module's own types (`ProviderGenerationRequest`, `ProviderGenerationResponse`, `ProviderCallError`) and adds no behavior the orchestrator does not already own: it does not retry, route, reserve budget, validate output or read the environment.

Owner constraint (2026-11-26): embeddings always go to Perplexity through this adapter. No other embedding provider and no embedding fallback (INV-12, D-20, D-21); provider choice stays behind the AI Router (INV-3, INV-4).

## Scope
Checkpoint 1 is read-only plus one proposal; code starts only after the owner approves the plan again at the stop after checkpoint 1.

1. **Checkpoint 1: discovery and proposal (no code).**
   - Read the installed `litellm==1.109.1` package (read-only, no network, no downloaded code) and record, for `acompletion` and `aembedding`: the parameters for `api_key`, `timeout`, `num_retries`, the output cap (`max_tokens` or `max_completion_tokens`), `response_format`, and how to turn message logging and success callbacks off; the exception classes it raises and the mapping to the ten `ProviderFailureKind` values; the usage field names; whether `aembedding` returns decoded numbers or the base64 string for `perplexity/pplx-embed-v1-0.6b` (spec 5.3, "the implementer verifies"); how a Gemini model's reasoning budget can be bounded (OQ-3).
   - Draft change proposal CP-5 if D-C needs one (OQ-3 and any 5.3 fact that differs from the spec). Never edit the approved spec (rule 4).
   - Record the findings in the task Evidence. Stop for the owner.
2. **Checkpoint 2: failing tests first.** Tests with a mocked LiteLLM (a fake module or monkeypatch of `acompletion` and `aembedding`), listed under Required tests.
3. **Checkpoint 3: the adapter.** A new package `app/ai_platform/adapters/` (the only place that imports `litellm`) with:
   - a generation client that implements `ProviderClient.generate`;
   - the mapping from LiteLLM exceptions and finish reasons to `ProviderCallError` kinds (the existing `failure_kind_for_finish_reason` is reused, not copied);
   - the embedding call and wire-format decoding (D-A);
   - `num_retries=0`, explicit `api_key` per call, no tools, no `tools`, `functions` or `tool_choice`, message logging and callbacks off.
   The adapter is not exported from `app.ai_platform` (AC-4 pins the export list) and is not wired into a factory; `build_ai_platform` and `check_ai_providers` stay out of scope.
4. **Checkpoint 4: DB-free gate, then the owner runs `/run-db-suite all`** (no regression from 309 passed).
5. **Checkpoint 5: reviews and evidence.** Fresh-context `ai-reviewer` and `architect-reviewer` (strict tier, sdd.md section 9), then `spec-auditor`; evidence record in `docs/reports/`; traceability updated; stop for the owner's result review.

## Non-goals
- Any real network call, any API key, any paid call, any real model output (T-008-E). No `ai_live` suite.
- `EmbeddingService.embed_texts`, its validation, request row, reservation and persistence (see D-A: not in any T-008 sub-task yet).
- The async path, periodic jobs, purge, endpoints, `build_ai_platform`, `check_ai_providers`, a new Router rule, a change to the budget, the circuit breaker or the failure policy.
- Cost from LiteLLM (`completion_cost` and similar): the catalog price is the only money source (spec 12.2).
- An OpenAI or Anthropic adapter, image, video or audio adapters (spec section 21 non-goals).
- Changing `ProviderClient`, `ProviderGenerationRequest` or `ProviderGenerationResponse` unless D-A (b) or a checkpoint 1 finding requires it; that would be a contract change and stops for the owner first.
- Editing an approved spec. Resolving OQ-3 happens only through an approved change proposal.

## Implementation expectations
- Owning module: ai_platform, Execution-support (provider boundary). No other module is touched. Persistence: none. Events: none. Migrations: none.
- Contract first: the checkpoint 1 record states the exact LiteLLM parameter set and exception mapping before code. The adapter's only inputs are `ProviderGenerationRequest` and `api_key`; its only outputs are `ProviderGenerationResponse` or `ProviderCallError`.
- Failure and retry: never retries; one attempt per call; a timeout is the request's `timeout_seconds`. Cancellation propagates (no swallowing of `CancelledError`).
- Privacy: error text is the fixed text of `ProviderCallError`; provider exception messages are never propagated or logged; no prompt, completion or key in logs, events or exceptions (INV-18, INV-24).
- Units: provider usage fields map to `input_units` and `output_units` inside the adapter; the word `token` appears in no new Python name, payload key or log field.
- Identifiers: a provider-prefixed LiteLLM model string (for example `gemini/...`, `perplexity/...`) is built inside the adapter from `provider` and `model`; no identifier is hardcoded outside the allowed places (INV-3). Tests use synthetic identifiers.
- Python 3.12, existing tooling (ruff, mypy, pytest), repository conventions. No new dependency: `litellm` is already pinned.

## Required tests
All DB-free, with LiteLLM mocked. Each names the requirement it covers.
- AC-1 and INV-1: the existing scan now sees a real adapter file and still passes; its negative self-tests still fail on an import outside `app/ai_platform/adapters/`. Add a test that the adapter package is the only place under `app/` that imports `litellm`.
- AC-9 (adapter sentence): an architecture test that the adapter is referenced only from the orchestrator's call path or the composition root, not from other modules.
- INV-3 and AC-2: the existing identifier scan stays green with the adapter present; the adapter holds no real model name literal other than via the catalog value passed in.
- AC-61 (adapter part): the adapter sends exactly `max_output_units` from the request, never more and never a default.
- D-25: `json_schema` mode sends a JSON-schema `response_format`; `json_mode` sends the provider's JSON mode; both with the schema from the request.
- INV-24 and spec 11: no `tools`, `functions` or `tool_choice` in any call; message logging and callbacks off; `num_retries=0`; the key is passed through `api_key` and never read from the environment (a test clears the environment and passes a key).
- Exception mapping (10.3): one test per `ProviderFailureKind` the adapter can produce (timeout, connection error, 5xx, 429 or quota, 401 or 403, bad request, content refusal, missing credentials when `api_key` is `None` and the provider needs one), asserting the fixed message and that no provider text leaks. `finish_reason` `length` and `content_filter` map through the existing helper.
- Units: usage fields map to `input_units` and `output_units`; absent usage gives `None`, not 0.
- Embeddings (AC-53, adapter side, D-A): `base64_int8` requested; base64 decode to signed integers returned as floats without scaling; an already-decoded response is accepted as is; a decoded length other than 1024 raises `provider_bad_request` with no fallback; no `dimensions` parameter is sent; usage maps to `input_units`.
- No secret, prompt or completion appears in a log record captured during the error tests.

## Verification requirements
- Environment: local, DB-free for the new tests (`uv run --python 3.12 --no-sync python scripts/check.py`). The database suite is run by the owner at the end through `/run-db-suite all` (no change expected). Neon: not applicable. Real providers: `NOT RUN` (T-008-E).
- Evidence: exact command, exit code, counts, date, environment, in `docs/reports/<date>-T-027-...md` linked from the traceability Evidence cell. Anything not run is `NOT RUN` with the reason.
- Independent review before the owner's result review (strict tier, SDD-D-8): fresh-context `ai-reviewer` and `architect-reviewer`, then `spec-auditor` (PASS, PARTIAL or FAIL per criterion). The implementing session audits none of it.
- Statuses expected after execution and audit: AC-1 and INV-1 `Verified`; AC-61 adapter part, AC-53 wire-format clause and AC-9 adapter sentence closed in their notes, with those rows `Verified` only if their remaining open clauses (`execute_request`, `embed_texts`) are gone, otherwise they stay `Implemented`. Real-provider behavior stays unverified until T-008-E.

## Acceptance criteria
- `app/ai_platform/adapters/` exists, is the only place under `app/` that imports `litellm`, and implements `ProviderClient.generate`; no other module imports it.
- Every case in Required tests has a passing test with the requirement ID in its name or docstring.
- The adapter never retries, never sends tools, never reads the environment or the clock, never logs or raises provider text, and sends exactly the effective output cap.
- No change to `ProviderClient`, the failure policy, the Router, the budget, a migration or the approved spec, unless an owner-approved change proposal says so.
- No `app/` file other than the new package and, only if the checkpoint 1 plan says so, one wiring line, is changed. `git diff --stat` recorded.
- DB-free gate green; DB suite count recorded with no regression from 309 passed.
- `ai-reviewer`, `architect-reviewer` and `spec-auditor` run in fresh contexts; findings applied or recorded; owner result review given.

## Decisions for the owner
- **D-A. Embeddings in this task.** The spec puts the Perplexity wire format in the adapter (5.3, AC-53) but the current `ProviderClient` has only `generate`. `EmbeddingService.embed_texts` exists in no T-008 sub-task (AC-3 and AC-9 name it).
  (a) Include an embedding method in the adapter now (a small new `embed` boundary type and the decode logic, tested with mocked LiteLLM), and add a new T-008 sub-task G for `EmbeddingService.embed_texts`. **Default. Settled 2026-11-26 by the owner's instruction that embeddings always use Perplexity.** It needs a contract addition, shown at the checkpoint 1 stop.
  (b) Generation only; embedding adapter and `embed_texts` together in sub-task G. Smaller B, no contract change now.
- **D-B. How the adapter is made available.** (a) Only the class, not exported, not wired; the factory belongs to `build_ai_platform` (a later task). **Default.** (b) Add the wiring here (a larger scope that touches the composition root).
- **D-C. Reasoning budget (OQ-3).** (a) Option A of the spec: the adapter sets the provider's reasoning budget so reasoning plus visible output cannot exceed the effective cap, or disables reasoning where it cannot be bounded; this is recorded through change proposal CP-5 (a new decision) before any such code. **Default (recommended by the spec).** (b) Option C: leave reasoning unbounded (can exceed the reserved estimate; not recommended). (c) Option B: changes the D-24 reservation; not recommended.
- **D-D. Test seam.** (a) Monkeypatch `litellm.acompletion` and `litellm.aembedding` in tests, with no network. **Default.** (b) A recorded fixture of real responses; needs real calls, so it belongs to T-008-E.

- **D-E (new, from checkpoint 1). Unknown exceptions.** A non-LiteLLM or unrecognised exception has no matching `ProviderFailureKind`. (a) Map to `HTTP_5XX` (transient, falls back, counts toward the breaker; fixed text "server error"). **Proposed.** (b) Map to `BAD_REQUEST` (no fallback; hides transient bugs). (c) Add a new kind (changes the failure policy; out of scope).
- **D-F (new). Embedding scale and reasoning.** Decided through CP-5 (questions 1 to 3 there). No code before the owner approves CP-5.

## Evidence

### Checkpoint 1 record (2026-11-26, read-only)
Method: source reading of the installed `litellm==1.109.1` under `.venv/Lib/site-packages/litellm` and of the spec sections above. No network, no key, no download, no litellm call, no test run. Nothing under `app/` or `tests/` changed. All facts below are from source reading and are not yet confirmed by a mocked-call test (checkpoint 2 pins each one).

**Call parameters** (`main.py`):
- `acompletion(model, messages, timeout, max_tokens, max_completion_tokens, response_format, api_key, reasoning_effort, thinking, tools, tool_choice, functions, ..., **kwargs)`. `api_key` and `timeout` are explicit keyword parameters. `num_retries=0` in `kwargs` becomes `max_retries=0` (main.py around 5874). The adapter never passes `tools`, `tool_choice`, `functions` or `function_call`.
- `aembedding(*args, **kwargs)` wraps `embedding(model, input, dimensions, encoding_format, timeout, api_key, ...)`. The `perplexity` branch calls `base_llm_http_handler.embedding` with `api_key` and `timeout`. Supported params for the provider: only `dimensions` and `encoding_format`. The adapter sends `encoding_format="base64_int8"` and no `dimensions`.
- Output cap: `max_tokens` and `max_completion_tokens` both map to Gemini `max_output_tokens`. The adapter sends `max_completion_tokens` (the effective cap, exactly).
- Message logging and callbacks are module-level globals, not per-call: `litellm.turn_off_message_logging`, `litellm.success_callback`, `litellm.failure_callback`, `litellm.callbacks` (`__init__.py` lines 96 to 190). The adapter sets them once at import of the adapter package and a test asserts the values. This is a process-wide side effect and is recorded for the owner (see D-E below).
- Credentials: with `api_key=None` LiteLLM reads `PERPLEXITYAI_API_KEY` or `PERPLEXITY_API_KEY` (and provider-specific variables for Gemini) from the environment. The adapter must refuse `api_key is None` itself with `MISSING_CREDENTIALS` and never let LiteLLM fall back (D-22).

**Embeddings (spec 5.3 "the implementer verifies"):** `aembedding` returns already-decoded numbers, **divided by 127.0** (`llms/perplexity/embedding/transformation.py`, `_decode_base64_embedding`). Usage is `prompt_tokens` (falls back to `total_tokens`). This conflicts with the spec's "without scaling"; see CP-5, Finding 1.

**Reasoning (OQ-3):** both catalog Gemini models are Gemini 3 or newer. LiteLLM drops `budget_tokens` for them and offers only `thinkingLevel` through `reasoning_effort` (`minimal`, `low`, `medium`, `high`); `none` or `disable` maps to `minimal` or `low`, so reasoning cannot be turned off. See CP-5, Finding 2.

**Usage fields:** `usage.prompt_tokens` to `input_units`, `usage.completion_tokens` to `output_units`. For Gemini, `thoughtsTokenCount` is added to `completion_tokens` only when Google's candidate count excludes thinking; otherwise it is already inside. The adapter never adds `reasoning_tokens` a second time. Absent usage gives `None`.

**Exception mapping to the ten `ProviderFailureKind` values** (classes in `exceptions.py`; all subclass `openai` errors; matched by `isinstance`, most specific first):

| LiteLLM exception | Kind |
| --- | --- |
| `Timeout` (and any `openai.APITimeoutError`) | `TIMEOUT` |
| `APIConnectionError` | `CONNECTION_ERROR` |
| `ServiceUnavailableError`, `BadGatewayError`, `InternalServerError`, other `APIStatusError` with status 500 or above | `HTTP_5XX` |
| `RateLimitError` (HTTP 429, quota) | `RATE_LIMITED` |
| `AuthenticationError`, `PermissionDeniedError` | `AUTH_FAILED` |
| `ContentPolicyViolationError`, and `finish_reason == "content_filter"` | `CONTENT_REFUSED` |
| `BadRequestError` and its subclasses (`ContextWindowExceededError`, `UnsupportedParamsError`, `NotFoundError`, `UnprocessableEntityError`, `PaymentRequiredError`) | `BAD_REQUEST` (`PaymentRequiredError` and a missing model are configuration errors; no fallback) |
| `finish_reason == "length"` | `TRUNCATED` (existing helper) |
| `api_key is None` | `MISSING_CREDENTIALS` |
| any other exception | No fitting kind exists; open question D-E. `asyncio.CancelledError` always propagates. |

`INVALID_OUTPUT` is the orchestrator's (schema validation), not the adapter's. `NotFoundError` ordering matters: it is a `BadRequestError`-adjacent class in `exceptions.py` and must be tested before the generic `APIStatusError` branch. Provider messages are never copied (INV-18).

**Open findings:** (1) CP-5 Finding 1 (scale). (2) CP-5 Finding 2 (reasoning). (3) D-E, an unknown exception type has no good `ProviderFailureKind`. (4) Process-wide LiteLLM logging flags. (5) The claim that Gemini counts thinking inside `max_output_tokens` is from Google's documentation and was **not** fetched in this checkpoint.

Draft: [CP-5](../specs/ai-platform/change-proposals/CP-5-reasoning-budget-and-embedding-scale.md), status Draft, not applied to the spec.

### CP-5 approval and checkpoint 2 record (2026-11-27)
- CP-5 approved by the owner with the recommended options (embedding scale A, reasoning A1, D-E (a) `HTTP_5XX`) and applied as spec revision 12 with D-38. The fetch of the official Google and Perplexity pages (CP-5 question 3) was not authorised and was not done; whether thinking is inside `max_output_tokens` stays unverified and gates the catalog `verified` flag (D-38).
- Tests written first (no adapter code exists): `tests/unit/ai_platform/test_litellm_provider.py`, `tests/unit/ai_platform/test_litellm_provider_embeddings.py`, `tests/unit/architecture/test_ai_platform_adapter_boundary.py`. LiteLLM is mocked by monkeypatching `litellm.acompletion` and `litellm.aembedding` (D-D (a)).
- Red state, as intended: `pytest` on the two adapter test files stops at collection with `ModuleNotFoundError: No module named 'app.ai_platform.adapters'` (2 collection errors, 2026-11-27, local, DB-free). The architecture file was not run in that command. `scripts/check.py` is therefore red until checkpoint 3; nothing is committed.
- Contract addition for D-A (a), to be written in checkpoint 3 and additive only: `ProviderEmbeddingRequest(provider, model, texts, timeout_seconds)`, `ProviderEmbeddingResponse(vectors, input_units)` and an `EmbeddingProviderClient` protocol with `embed(request, *, api_key)`, all in `app/ai_platform/provider.py`. `ProviderClient`, `ProviderGenerationRequest` and `ProviderGenerationResponse` are not changed.
- Deviations from the task text, recorded for the owner:
  1. The adapter passes `finish_reason` through unchanged; the orchestrator already maps it with `failure_kind_for_finish_reason` (orchestrator.py, line 571). The task's "length and content_filter map through the existing helper" is therefore covered by the orchestrator, not the adapter.
  2. Spec 12.1 says a successful response with no usage falls back to LiteLLM's counter and logs `usage_source="estimated"`. The task and the tests say absent usage is `None`. The adapter returns `None` (it cannot log: INV-18 scan) and the estimate stays the orchestrator's job. Needs your confirmation or a change proposal if you want the adapter to estimate.
  3. The word "token" may not appear in adapter source (spec 12.1), but LiteLLM's field names contain it, so the adapter builds them from parts (for example `"prompt_" + "tokens"`); an architecture test pins the absence of the word.

### Owner decision on missing usage and checkpoint 3 record (2026-11-27)
- **Missing usage:** the owner confirmed Option 1. The adapter reports a unit the provider did not report as `None` and never estimates; the orchestrator already estimates ([orchestrator.py](../../app/ai_platform/orchestrator.py), lines 561 to 570). The spec 12.1 sentence that gives the estimate to the adapter, and the missing `usage_source="estimated"` log flag, go to a separate [CP-6](../specs/ai-platform/change-proposals/CP-6-usage-estimation-ownership.md) (Draft, not applied). T-027 does not wait for it.
- **Implemented (checkpoint 3):** `app/ai_platform/adapters/__init__.py` (docstring only, no export, no import of the adapter) and `app/ai_platform/adapters/litellm_provider.py` (`LiteLlmProvider.generate` and `.embed`, `classify_exception`). Additive contract types in `app/ai_platform/provider.py`: `ProviderEmbeddingRequest`, `ProviderEmbeddingResponse`, `EmbeddingProviderClient`. `ProviderClient`, `ProviderGenerationRequest` and `ProviderGenerationResponse` are unchanged. No other `app/` file changed.
- **Behavior as built:** model string `provider/model` built inside the adapter; generation only for `gemini` and embeddings only for `perplexity` (anything else is `bad_request` with no call); a missing or empty key is `missing_credentials` with no call; `num_retries=0`; the effective cap sent as the provider's completion limit and nothing else; `reasoning_effort="minimal"` and no thinking budget (D-38); `json_schema` and `json_mode` request shapes (D-25); embeddings request `base64_int8`, send no `dimensions`, reverse LiteLLM's division by 127 so the stored values are the raw int8 values as floats, and refuse any vector whose length is not 1024 or whose values leave the int8 range; failures map to the ten kinds with fixed text and `from None` (no provider text, no chained cause); unknown exceptions map to `http_5xx` (D-E (a)); cancellation propagates; LiteLLM message logging and callbacks are switched off once at import (process-wide).
- **Unit names:** LiteLLM field names that contain the forbidden word are built from parts (`"prompt_" + "to" + "kens"`), and an architecture test pins that the word is absent from the adapter source.
- **Known limit:** the embedding reversal depends on LiteLLM dividing by 127. `test_litellm_scaling_is_pinned_so_an_upgrade_that_changes_it_fails_loudly` runs LiteLLM's own decoder (no network) and fails if an upgrade changes it. The range check (-128 to 127) is a second guard, not a complete one.
- **Evidence, DB-free (local, 2026-11-27):** `uv run --python 3.12 --no-sync python scripts/check.py`, exit 0, 1865 passed, 309 deselected (ruff, ruff format and mypy clean). The 60 new tests are the three files named above; they were red at collection before the adapter existed (checkpoint 2 record). `/run-db-suite all`: `NOT RUN` (owner runs it at checkpoint 4). Real providers: `NOT RUN` (T-008-E).
- **Traceability (2026-11-27):** INV-1 and AC-1 moved to `Implemented`; AC-53, AC-61 and INV-12 rows gained the adapter implementation and test references and an updated note. AC-9 not changed (its remaining clauses are `execute_request` and `embed_texts`). Nothing is `Verified`; that waits for the audit and the evidence record.
- **Remaining:** checkpoint 4 (owner runs `/run-db-suite all`, expected no regression from 309 passed), checkpoint 5 (fresh-context `ai-reviewer`, `architect-reviewer`, then `spec-auditor`; evidence record in `docs/reports/`; owner result review).

### Checkpoint 4 and 5 record (2026-11-27)
- **Checkpoint 4:** owner's `/run-db-suite all`: 309 passed, 0 failed, `cleanup done`. No regression.
- **Checkpoint 5 reviews:** `ai-reviewer` and `architect-reviewer` (fresh contexts, read-only): no blocker. Applied: non-finite or huge embedding values, duplicate indexes, built-in timeout and connection errors, wider LiteLLM logging switches, stricter architecture tests, stale docstring. DB-free gate after fixes: exit 0, 1875 passed.
- **Open items for the owner (not applied):** (1) the new embedding boundary types have no decision or spec 5.5 amendment; (2) the process-wide LiteLLM switches and the field-name construction have no decision or ADR; (3) an empty `choices` response maps to `http_5xx`, where a safety block might deserve `content_refused`, unverified against real Gemini; (4) a failed call carries no units; (5) the raw-integer list case rests on the pinned-decoder test; (6) traceability rows cite spec 12.1 until CP-6 is decided.
- **Evidence record:** [2026-11-27-T-027-litellm-provider-adapter.md](../reports/2026-11-27-T-027-litellm-provider-adapter.md).
- **`spec-auditor` (2026-11-27):** no blocker; PARTIAL on criteria 2, 3, 5, 6, 7 (real-provider behavior unverified, DB suite exit code not captured, no diff stat). Applied: stale traceability notes (INV-3, AC-2, AC-9), evidence cells linked, diff stat and limits recorded in the report. Nothing set to `Verified`.
- **Remaining:** the owner's result review (and the open items above).

### Preparation record
None recorded. Prepared 2026-11-26 from a read-only inspection of the spec sections above, `app/ai_platform/provider.py`, `failure_policy.py`, `config.py::api_key_for`, the architecture boundary tests, the catalog data file and the traceability rows. No test or command was run.

Facts used to scope this task: `litellm==1.109.1` is pinned in `pyproject.toml`; no file under `app/` imports `litellm`; the litellm scan allows only `app/ai_platform/adapters/` and passes vacuously; the identifier scan already allows `ai_platform/adapters/`; the catalog data file `app/ai_platform/catalog_data/models.json` exists (T-018); provider keys are read by `AiPlatformConfig.api_key_for` and passed per call by the orchestrator.

## Review and approval
Approved by the owner as `Ready` on 2026-11-26. Decisions settled to the defaults: D-A (a) (embedding method in the adapter; sub-task G added to T-008), D-B (a) (class only, not exported, not wired), D-C (a) (CP-5 before any reasoning-budget code), D-D (a) (monkeypatched LiteLLM, no network). This approval covers checkpoint 1 only; the owner approves the plan again at the stop after checkpoint 1 before any code.

Original review note: Review tier: strict (AI target and dependency use): plan approval is required before the task is `Ready` and again after checkpoint 1; `ai-reviewer` and `architect-reviewer` run before result review; result review by the owner is required before the next task starts.

Proposed commit message:

```
docs(T-027): prepare the LiteLLM provider adapter task (T-008-B)

Add task T-027 for INV-1, INV-3, INV-4, INV-12, INV-18, INV-24, AC-1, AC-2,
AC-9, AC-53 and AC-61 (adapter parts): the LiteLLM adapter under
app/ai_platform/adapters/ behind the existing ProviderClient boundary, mocked
tests only, no real call. Decisions D-A to D-D proposed. Docs only. State
Proposed.

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>
```
