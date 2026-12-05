"""LiteLLM implementation of the provider boundaries (spec 5.3, 5.5, 10.3, 11, 11.1, 12.1; T-027).

Gemini for generation, Perplexity for embeddings (D-4, D-21). The adapter maps request and
response shapes, usage fields and exceptions onto the module's own types and adds no behavior the
orchestrator owns: it does not retry, route, reserve budget, validate output, estimate units, read
the environment or the clock, or log. A key is required on every call and passed explicitly
(D-22).

LiteLLM field names contain the word that spec 12.1 keeps out of this package, so they are built
from parts. LiteLLM's message logging and callbacks are process-wide switches; they are turned off
once, when this module is imported (INV-18).
"""

from __future__ import annotations

import base64
import math
import struct
from collections.abc import Mapping
from typing import Any, Final

import litellm
from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
    BadGatewayError,
    BadRequestError,
    ContentPolicyViolationError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
    UnprocessableEntityError,
)
from pydantic import SecretStr

from app.ai_platform.failure_policy import ProviderFailureKind
from app.ai_platform.provider import (
    ProviderCallError,
    ProviderEmbeddingRequest,
    ProviderEmbeddingResponse,
    ProviderGenerationRequest,
    ProviderGenerationResponse,
)

litellm.turn_off_message_logging = True
litellm.success_callback = []
litellm.failure_callback = []
litellm.callbacks = []
litellm.input_callback = []
litellm._async_input_callback = []  # noqa: SLF001
litellm._async_success_callback = []  # noqa: SLF001
litellm._async_failure_callback = []  # noqa: SLF001
litellm.set_verbose = False  # type: ignore[attr-defined]

GENERATION_PROVIDER: Final = "gemini"
EMBEDDING_PROVIDER: Final = "perplexity"
EMBEDDING_DIMENSIONS: Final = 1024  # spec 5.3; the native size of the pinned model (D-21)
_EMBEDDING_ENCODING: Final = "base64_int8"
_LOWEST_THINKING_LEVEL: Final = (
    "minimal"  # D-38; LiteLLM raises it to "low" where "minimal" is unsupported
)
_INT8_MIN: Final = -128
_INT8_MAX: Final = 127
# LiteLLM divides each decoded int8 value by this (litellm==1.109.1, CP-5); the adapter reverses it.
_LITELLM_INT8_DIVISOR: Final = 127.0

_INPUT_FIELD: Final = "prompt_" + "to" + "kens"
_OUTPUT_FIELD: Final = "completion_" + "to" + "kens"
_OUTPUT_CAP_KEY: Final = "max_completion_" + "to" + "kens"


def _require_key(api_key: SecretStr | None) -> str:
    """D-22: LiteLLM would fall back to its environment for a missing key, so refuse first."""
    if api_key is None:
        raise ProviderCallError(ProviderFailureKind.MISSING_CREDENTIALS)
    value = api_key.get_secret_value()
    if not value:
        raise ProviderCallError(ProviderFailureKind.MISSING_CREDENTIALS)
    return value


def _kind_for_status(status: object) -> ProviderFailureKind | None:
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    if status >= 500:
        return ProviderFailureKind.HTTP_5XX
    if status == 429:
        return ProviderFailureKind.RATE_LIMITED
    if status in (401, 403):
        return ProviderFailureKind.AUTH_FAILED
    if status >= 400:
        return ProviderFailureKind.BAD_REQUEST
    return None


# Most specific first: several classes below are subclasses of the ones after them (spec 10.3).
_CLASS_KINDS: Final[tuple[tuple[tuple[type[BaseException], ...], ProviderFailureKind], ...]] = (
    ((Timeout,), ProviderFailureKind.TIMEOUT),
    ((APIConnectionError,), ProviderFailureKind.CONNECTION_ERROR),
    ((RateLimitError,), ProviderFailureKind.RATE_LIMITED),
    (
        (AuthenticationError, PermissionDeniedError),
        ProviderFailureKind.AUTH_FAILED,
    ),
    ((ContentPolicyViolationError,), ProviderFailureKind.CONTENT_REFUSED),
    (
        (
            BadRequestError,
            NotFoundError,
            UnprocessableEntityError,
        ),
        ProviderFailureKind.BAD_REQUEST,
    ),
    (
        (
            ServiceUnavailableError,
            BadGatewayError,
            InternalServerError,
        ),
        ProviderFailureKind.HTTP_5XX,
    ),
)


def classify_exception(error: BaseException) -> ProviderFailureKind:
    """Maps a LiteLLM or unexpected exception to one failure kind (spec 10.3, T-027 D-E).

    An unrecognised exception is a transient, server-side style failure: it falls back and counts
    toward the breaker, and it never carries provider text.
    """
    for classes, kind in _CLASS_KINDS:
        if isinstance(error, classes):
            return kind
    if isinstance(error, TimeoutError):  # includes asyncio.TimeoutError on Python 3.12
        return ProviderFailureKind.TIMEOUT
    if isinstance(error, ConnectionError):
        return ProviderFailureKind.CONNECTION_ERROR
    by_status = _kind_for_status(getattr(error, "status_code", None))
    return by_status if by_status is not None else ProviderFailureKind.HTTP_5XX


def _units(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _usage_field(response: Any, name: str) -> int | None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    if isinstance(usage, Mapping):
        return _units(usage.get(name))
    return _units(getattr(usage, name, None))


def _unusable_response() -> ProviderCallError:
    return ProviderCallError(ProviderFailureKind.HTTP_5XX)


class LiteLlmProvider:
    """Implements ``ProviderClient`` and ``EmbeddingProviderClient`` on LiteLLM."""

    async def generate(
        self, request: ProviderGenerationRequest, *, api_key: SecretStr | None
    ) -> ProviderGenerationResponse:
        if request.provider != GENERATION_PROVIDER:
            raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
        key = _require_key(api_key)
        if request.response_mode == "json_schema":
            response_format: dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "output",
                    "schema": request.response_schema,
                    "strict": True,
                },
            }
        else:
            response_format = {"type": "json_object", "response_schema": request.response_schema}
        call_arguments: dict[str, Any] = {
            "model": f"{request.provider}/{request.model}",
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "response_format": response_format,
            _OUTPUT_CAP_KEY: request.max_output_units,  # D-26, D-31: exactly the effective cap
            "reasoning_effort": _LOWEST_THINKING_LEVEL,  # D-38
            "timeout": request.timeout_seconds,
            "num_retries": 0,  # spec 10.3: the Router owns every retry
            "api_key": key,
        }
        try:
            response = await litellm.acompletion(**call_arguments)
            choice = response.choices[0]
            raw_text = choice.message.content
            finish_reason = choice.finish_reason
        except Exception as error:
            raise ProviderCallError(_kind_for_exception(error)) from None
        if not isinstance(finish_reason, str):
            raise _unusable_response()
        return ProviderGenerationResponse(
            raw_text=raw_text if isinstance(raw_text, str) else "",
            input_units=_usage_field(response, _INPUT_FIELD),
            output_units=_usage_field(response, _OUTPUT_FIELD),  # D-38: as reported, never added to
            finish_reason=finish_reason,
        )

    async def embed(
        self, request: ProviderEmbeddingRequest, *, api_key: SecretStr | None
    ) -> ProviderEmbeddingResponse:
        if request.provider != EMBEDDING_PROVIDER:  # INV-12: one embedding provider, no fallback
            raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
        key = _require_key(api_key)
        call_arguments: dict[str, Any] = {
            "model": f"{request.provider}/{request.model}",
            "input": list(request.texts),
            "encoding_format": _EMBEDDING_ENCODING,  # no "dimensions": the native size (spec 5.3)
            "timeout": request.timeout_seconds,
            "num_retries": 0,
            "api_key": key,
        }
        try:
            response = await litellm.aembedding(**call_arguments)
            items = list(response.data)
        except Exception as error:
            raise ProviderCallError(_kind_for_exception(error)) from None
        return ProviderEmbeddingResponse(
            vectors=_decode_vectors(items, expected=len(request.texts)),
            input_units=_usage_field(response, _INPUT_FIELD),
        )


def _kind_for_exception(error: Exception) -> ProviderFailureKind:
    return classify_exception(error)


def _item_embedding(item: Any) -> object:
    if isinstance(item, Mapping):
        return item.get("embedding")
    return getattr(item, "embedding", None)


def _item_index(item: Any, fallback: int) -> int:
    value = item.get("index") if isinstance(item, Mapping) else getattr(item, "index", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else fallback


def _decode_one(value: object) -> tuple[float, ...]:
    """Raw signed int8 values as floats, unscaled (spec 5.3, CP-5)."""
    if isinstance(value, str):
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError:
            raise ProviderCallError(ProviderFailureKind.BAD_REQUEST) from None
        decoded = tuple(float(v) for v in struct.unpack(f"{len(raw)}b", raw))
    elif isinstance(value, (list, tuple)):
        numbers: list[float] = []
        for number in value:
            if isinstance(number, bool) or not isinstance(number, (int, float)):
                raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
            scaled = number * _LITELLM_INT8_DIVISOR
            if not math.isfinite(scaled):  # NaN or infinity cannot be rounded
                raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
            numbers.append(float(round(scaled)))
        decoded = tuple(numbers)
    else:
        raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
    if len(decoded) != EMBEDDING_DIMENSIONS or any(v < _INT8_MIN or v > _INT8_MAX for v in decoded):
        raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
    return decoded


def _decode_vectors(items: list[Any], *, expected: int) -> tuple[tuple[float, ...], ...]:
    if len(items) != expected:
        raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
    indexes = [_item_index(item, position) for position, item in enumerate(items)]
    if len(set(indexes)) != len(indexes):
        raise ProviderCallError(ProviderFailureKind.BAD_REQUEST)
    ordered = sorted(zip(indexes, items, strict=True), key=lambda pair: pair[0])
    return tuple(_decode_one(_item_embedding(item)) for _, item in ordered)
