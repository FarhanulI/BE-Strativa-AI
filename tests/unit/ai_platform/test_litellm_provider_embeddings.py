"""T-027 checkpoint 2: the Perplexity embedding path of the LiteLLM adapter, LiteLLM mocked.

Covers AC-53 (adapter side), INV-12 (no embedding fallback), D-20, D-21, D-22 and CP-5 finding 1
(raw int8 values; the adapter reverses LiteLLM's division by 127). No network, no key, synthetic
text only.
"""

from __future__ import annotations

import base64
import struct
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from pydantic import SecretStr

from app.ai_platform.adapters.litellm_provider import LiteLlmProvider
from app.ai_platform.failure_policy import ProviderFailureKind
from app.ai_platform.provider import ProviderCallError, ProviderEmbeddingRequest

PROVIDER = "perplexity"
MODEL = "synthetic-embed-model"
SECRET_KEY = "synthetic-key-value-2"
DIMENSIONS = 1024
IN_FIELD = "prompt_" + "tokens"


def _raw_vector(offset: int = 0) -> list[int]:
    """1024 signed int8 values covering the whole range."""
    return [((index + offset) % 256) - 128 for index in range(DIMENSIONS)]


def _as_litellm_returns(values: list[int]) -> list[float]:
    """What litellm==1.109.1 returns for a Perplexity item: each int8 value divided by 127.0."""
    return [value / 127.0 for value in values]


def _embedding_response(vectors: list[Any], usage: int | None = 9) -> Any:
    return SimpleNamespace(
        data=[{"index": i, "embedding": vector} for i, vector in enumerate(vectors)],
        usage=None if usage is None else SimpleNamespace(**{IN_FIELD: usage}),
    )


def _request(**overrides: object) -> ProviderEmbeddingRequest:
    values: dict[str, object] = {
        "provider": PROVIDER,
        "model": MODEL,
        "texts": ("synthetic text one", "synthetic text two"),
        "timeout_seconds": 20.0,
    }
    values.update(overrides)
    return ProviderEmbeddingRequest(**values)  # type: ignore[arg-type]


class Recorder:
    def __init__(self, response: Any = None, error: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._response = response
        self._error = error

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


def _install(monkeypatch: pytest.MonkeyPatch, fake: Recorder) -> Recorder:
    monkeypatch.setattr(litellm, "aembedding", fake)
    return fake


def _two_vectors_recorder(monkeypatch: pytest.MonkeyPatch, usage: int | None = 9) -> Recorder:
    vectors = [_as_litellm_returns(_raw_vector(0)), _as_litellm_returns(_raw_vector(5))]
    return _install(monkeypatch, Recorder(_embedding_response(vectors, usage)))


async def _embed(request: ProviderEmbeddingRequest | None = None, key: str | None = SECRET_KEY):
    secret = None if key is None else SecretStr(key)
    return await LiteLlmProvider().embed(request or _request(), api_key=secret)


# --- request mapping ---


async def test_ac53_requests_base64_int8_and_sends_no_dimensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-53, spec 5.3: base64_int8 is requested; no truncation (dimensions) parameter is sent."""
    fake = _two_vectors_recorder(monkeypatch)
    await _embed()
    (call,) = fake.calls
    assert call["encoding_format"] == "base64_int8"
    assert "dimensions" not in call


async def test_model_string_input_timeout_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """INV-3, D-22: prefixed model, texts in order, explicit key and timeout."""
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.delenv("PERPLEXITYAI_API_KEY", raising=False)
    fake = _two_vectors_recorder(monkeypatch)
    await _embed()
    call = fake.calls[0]
    assert call["model"] == f"{PROVIDER}/{MODEL}"
    assert call["input"] == ["synthetic text one", "synthetic text two"]
    assert call["timeout"] == 20.0
    assert call["api_key"] == SECRET_KEY
    assert call["num_retries"] == 0


async def test_inv12_only_perplexity_embeds_and_there_is_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-12, D-20, D-21: any other embedding provider is refused with no call."""
    fake = _two_vectors_recorder(monkeypatch)
    with pytest.raises(ProviderCallError) as caught:
        await _embed(_request(provider="synthetic-other"))
    assert caught.value.kind is ProviderFailureKind.BAD_REQUEST
    assert fake.calls == []


async def test_missing_key_is_refused_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """D-22: no key, no call; LiteLLM would otherwise read the environment."""
    fake = _two_vectors_recorder(monkeypatch)
    with pytest.raises(ProviderCallError) as caught:
        await _embed(key=None)
    assert caught.value.kind is ProviderFailureKind.MISSING_CREDENTIALS
    assert fake.calls == []


# --- response decoding (CP-5 finding 1) ---


async def test_values_are_the_raw_int8_values_as_floats(monkeypatch: pytest.MonkeyPatch) -> None:
    """CP-5: LiteLLM divides by 127; the adapter returns the raw signed int8 values, exactly."""
    _two_vectors_recorder(monkeypatch)
    response = await _embed()
    assert response.vectors[0] == tuple(float(v) for v in _raw_vector(0))
    assert response.vectors[1] == tuple(float(v) for v in _raw_vector(5))
    assert all(len(vector) == DIMENSIONS for vector in response.vectors)


async def test_a_base64_string_item_decodes_to_signed_integers_without_scaling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-53: a raw base64 int8 payload decodes to signed integers as floats, unscaled."""
    raw = _raw_vector(3)
    encoded = base64.b64encode(struct.pack(f"{DIMENSIONS}b", *raw)).decode("ascii")
    _install(monkeypatch, Recorder(_embedding_response([encoded], usage=4)))
    response = await _embed(_request(texts=("synthetic text one",)))
    assert response.vectors == (tuple(float(v) for v in raw),)


def test_litellm_scaling_is_pinned_so_an_upgrade_that_changes_it_fails_loudly() -> None:
    """CP-5: litellm's own decoder (no network) pins the division by 127 the adapter reverses."""
    from litellm.llms.perplexity.embedding.transformation import PerplexityEmbeddingConfig

    raw = [-128, -1, 0, 1, 127]
    encoded = base64.b64encode(struct.pack(f"{len(raw)}b", *raw)).decode("ascii")
    decoded = PerplexityEmbeddingConfig._decode_base64_embedding(encoded)
    assert decoded == [value / 127.0 for value in raw]


@pytest.mark.parametrize("length", [0, 1, 1023, 1025])
async def test_ac53_a_decoded_length_other_than_1024_is_provider_bad_request(
    monkeypatch: pytest.MonkeyPatch, length: int
) -> None:
    """AC-53, spec 5.3: provider_bad_request, no fallback, no partial vectors."""
    bad = [0.0] * length
    _install(monkeypatch, Recorder(_embedding_response([bad])))
    with pytest.raises(ProviderCallError) as caught:
        await _embed(_request(texts=("synthetic text one",)))
    assert caught.value.kind is ProviderFailureKind.BAD_REQUEST


async def test_a_vector_count_that_differs_from_the_text_count_is_bad_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, Recorder(_embedding_response([_as_litellm_returns(_raw_vector())])))
    with pytest.raises(ProviderCallError) as caught:
        await _embed()  # two texts, one vector
    assert caught.value.kind is ProviderFailureKind.BAD_REQUEST


async def test_vectors_are_returned_in_index_order(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _raw_vector(0), _raw_vector(9)
    response = SimpleNamespace(
        data=[
            {"index": 1, "embedding": _as_litellm_returns(second)},
            {"index": 0, "embedding": _as_litellm_returns(first)},
        ],
        usage=SimpleNamespace(**{IN_FIELD: 2}),
    )
    _install(monkeypatch, Recorder(response))
    result = await _embed()
    assert result.vectors[0][0] == float(first[0]) and result.vectors[1][0] == float(second[0])


async def test_usage_maps_to_input_units(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_vectors_recorder(monkeypatch, usage=9)
    assert (await _embed()).input_units == 9


async def test_absent_usage_is_none_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_vectors_recorder(monkeypatch, usage=None)
    assert (await _embed()).input_units is None


# --- failures share the generation mapping (spec 10.3) ---


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (litellm.Timeout("SYNTHETIC-TEXT", MODEL, PROVIDER), ProviderFailureKind.TIMEOUT),
        (
            litellm.RateLimitError("SYNTHETIC-TEXT", PROVIDER, MODEL),
            ProviderFailureKind.RATE_LIMITED,
        ),
        (
            litellm.AuthenticationError("SYNTHETIC-TEXT", PROVIDER, MODEL),
            ProviderFailureKind.AUTH_FAILED,
        ),
        (
            litellm.BadRequestError("SYNTHETIC-TEXT", MODEL, PROVIDER),
            ProviderFailureKind.BAD_REQUEST,
        ),
    ],
)
async def test_failures_map_with_fixed_text_and_no_provider_text(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, kind: ProviderFailureKind
) -> None:
    _install(monkeypatch, Recorder(error=error))
    with pytest.raises(ProviderCallError) as caught:
        await _embed()
    assert caught.value.kind is kind
    assert "SYNTHETIC-TEXT" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 1e308])
async def test_a_non_finite_or_huge_value_is_a_bad_request_not_a_raw_exception(
    monkeypatch: pytest.MonkeyPatch, bad: float
) -> None:
    """AC-53: the adapter only ever raises ProviderCallError."""
    vector = _as_litellm_returns(_raw_vector(0))
    vector[3] = bad
    _install(monkeypatch, Recorder(_embedding_response([vector, vector])))
    with pytest.raises(ProviderCallError) as caught:
        await _embed()
    assert caught.value.kind is ProviderFailureKind.BAD_REQUEST


async def test_duplicate_indexes_are_a_bad_request(monkeypatch: pytest.MonkeyPatch) -> None:
    vector = _as_litellm_returns(_raw_vector(0))
    response = SimpleNamespace(
        data=[{"index": 0, "embedding": vector}, {"index": 0, "embedding": vector}],
        usage=None,
    )
    _install(monkeypatch, Recorder(response))
    with pytest.raises(ProviderCallError) as caught:
        await _embed()
    assert caught.value.kind is ProviderFailureKind.BAD_REQUEST
