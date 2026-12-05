# CP-5: Reasoning budget (OQ-3) and the Perplexity embedding scale (change proposal for the AI Platform spec)

- **Status:** Approved by the owner 2026-11-27 with the recommended options: embedding scale A (raw int8 values; the adapter reverses LiteLLM's division by 127), reasoning A1 (output cap plus the lowest thinking level), and D-E of T-027 (unknown exceptions map to `HTTP_5XX`). Applied as spec revision 12 with decision D-38. The official-documentation fetch (question 3) was not authorised: the claim that thinking is inside `max_output_tokens` stays unverified and gates the catalog `verified` flag (D-38). No code was changed by this proposal.
- **Raised by:** checkpoint 1 of task [T-027](../../../tasks/T-027-litellm-provider-adapter.md), from a read-only inspection of `litellm==1.109.1` on 2026-11-26 (no network, no call).
- **Spec revision it amends:** the current approved revision. Touches OQ-3 (section 19), section 5.3 (wire format) and section 12.1 (units). A new decision, proposed as D-38, is needed for OQ-3.
- **Rule:** SDD rules 4 and 15.

## Finding 1: embeddings are rescaled by LiteLLM (conflicts with section 5.3)

Section 5.3 says the adapter decodes signed int8 and returns the values as `float` **without scaling or normalization**, and that "if LiteLLM already returns decoded numbers, the adapter uses them as they are; the implementer verifies which".

Verified: LiteLLM already decodes for `perplexity/pplx-embed-v1-0.6b` (`llms/perplexity/embedding/transformation.py`, `_decode_base64_embedding`) and **divides every value by 127.0**. A list is returned as is. So "use them as they are" would store scaled values, which contradicts "without scaling".

Options:
- **A (recommended).** Keep the spec's rule (raw int8 values as floats) and have the adapter undo LiteLLM's step: `round(v * 127.0)` per element, as a float. Exact, because the values are `k / 127.0` for integer `k` in [-128, 127]. Records an adapter dependency on LiteLLM's scaling; one test pins it, so a LiteLLM upgrade that changes it fails loudly.
- **B.** Amend 5.3: the stored vectors are the int8 values divided by 127.0 (range about [-1.0, 1.0]). Simpler adapter, and the scaling is then part of `embedding_version` (`v1-d1024` would need a bump or a note), because vectors would differ from raw int8 ones. OQ-1 (distance metric) is still open and unaffected for cosine.
- **C.** Bypass LiteLLM for embeddings. Rejected: INV-1 and the T-017 decision make LiteLLM the provider layer.

Also verified: `aembedding` accepts `api_key`, `timeout`, `encoding_format` and `dimensions` for this provider; the supported params are only `dimensions` and `encoding_format`. If `api_key` is `None` LiteLLM falls back to `PERPLEXITYAI_API_KEY` or `PERPLEXITY_API_KEY` from the environment, so the adapter must refuse a `None` key itself (D-22, `provider_not_configured`) and never rely on that. Usage is `prompt_tokens` (falls back to `total_tokens`), which maps to `input_units`.

## Finding 2: a Gemini reasoning budget cannot be set exactly (OQ-3)

Both catalog Gemini models (`gemini-3.5-flash-lite`, `gemini-3.8-flash`) are Gemini 3 or newer. For these LiteLLM uses `thinkingLevel`, not a numeric budget:
- `thinking={"type": "enabled", "budget_tokens": N}` has `budget_tokens` **dropped** with a warning (`_LEVEL_ONLY_BUDGET_REASON`).
- `reasoning_effort` maps to `thinkingLevel` `minimal`, `low`, `medium` or `high`. `none` or `disable` maps to `minimal` (or `low`) with `includeThoughts` false. Reasoning is **not fully off**.
- `max_tokens` and `max_completion_tokens` both map to `max_output_tokens`.

So Option A of OQ-3 as written ("reasoning plus visible output cannot exceed the effective cap") cannot be guaranteed from the adapter for these models by a budget. What can be done:
- **A1 (recommended).** The adapter sends `max_output_tokens` (the effective cap) and the lowest thinking level (`reasoning_effort="minimal"` where supported, else `"low"`), and the catalog step records, per model, whether the cap in `max_output_tokens` includes thinking (Google documents it as covering output plus thinking; this must be confirmed against the official page, which this checkpoint did not fetch). If thinking is inside the cap, the reservation of D-24 stays valid and no reasoning allowance is needed. Overshoot can only arrive as `finish_reason = length` (a truncation failure), never as an unbudgeted charge.
- **A2.** As A1, plus a settlement rule: if reported output units exceed the cap, settle the reported units and log the code only. Needs a spec line in 12.1 or 12.3.
- **B or C.** As in OQ-3. Not recommended.

Usage detail that matters for units: LiteLLM adds `thoughtsTokenCount` to `completion_tokens` only when Google's candidate count is exclusive of thinking; otherwise it is already inside. The adapter reads `completion_tokens` as `output_units` and never adds the reasoning count again. A test pins this.

## Proposed spec text (not applied)

- OQ-3 closed by new decision **D-38**: the adapter sends the effective cap as the provider output limit and the lowest supported thinking level; it never sends a numeric thinking budget for Gemini 3 or newer; the catalog records per model whether thinking is inside the cap (verified against official documentation with URL and date before the model is `verified`).
- Section 5.3, wire format: replace "returns them as `float` values without scaling" with the chosen option (A: raw values, adapter reverses LiteLLM's division by 127; B: scaled values, version note).
- Section 12.1: one sentence that `output_units` is the provider's completion usage and reasoning units are never added a second time.

## Owner questions

1. Embedding scale: A (raw int8 values, recommended) or B (scaled by 1/127)?
2. Reasoning: A1 (recommended), A2, B or C?
3. May the checkpoint 2 plan fetch the official Google and Perplexity pages (a read-only public fetch, no key) to confirm "thinking is inside `max_output_tokens`" and the embedding limits of 5.3, or do you want to supply them?

## Impact

- **Requirements:** no ID is reused. AC-53 and AC-61 keep their text if A and A1 are chosen. D-38 is new.
- **Code:** none until approved. Adapter only; no change to `ProviderClient` for reasoning.
- **Configuration, data, events:** none. No `.env` change.
- **Privacy:** no change. No content in logs or errors.
