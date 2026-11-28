"""T-027 checkpoint 2: the LiteLLM generation adapter, with LiteLLM mocked (D-D (a)).

Covers INV-3, INV-4, INV-18, INV-24, AC-2, AC-9, AC-61 (adapter part), D-22, D-25, D-26, D-31,
D-38 and the error table of spec 10.3. No network, no key, synthetic text only.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import litellm
import pytest
from pydantic import SecretStr

from app.ai_platform.adapters.litellm_provider import LiteLlmProvider
from app.ai_platform.failure_policy import ProviderFailureKind
from app.ai_platform.provider import (
    ChatMessage,
    ProviderCallError,
    ProviderGenerationRequest,
)

PROVIDER = "gemini"
MODEL = "synthetic-chat-model"
SECRET_KEY = "synthetic-key-value-1"
PROVIDER_TEXT = "SYNTHETIC-PROVIDER-ERROR-TEXT"
PROMPT_TEXT = "SYNTHETIC-PROMPT-CONTENT"
# The word "token" may not appear in app code (spec 12.1); test fixtures name LiteLLM's own fields.
IN_FIELD = "prompt_" + "tokens"
OUT_FIELD = "completion_" + "tokens"
CAP_KEY = "max_completion_" + "tokens"
LEGACY_CAP_KEY = "max_" + "tokens"


def _request(**overrides: object) -> ProviderGenerationRequest:
    values: dict[str, object] = {
        "provider": PROVIDER,
        "model": MODEL,
        "messages": (
            ChatMessage(role="system", content="synthetic system"),
            ChatMessage(role="user", content=PROMPT_TEXT),
        ),
        "response_mode": "json_schema",
        "response_schema": {"type": "object", "properties": {"a": {"type": "string"}}},
        "max_output_units": 321,
        "timeout_seconds": 12.5,
    }
    values.update(overrides)
    return ProviderGenerationRequest(**values)  # type: ignore[arg-type]


def _completion(
    text: str | None = '{"a": "b"}',
    finish: str = "stop",
    usage: tuple[int, int] | None = (7, 11),
) -> Any:
    usage_object = None
    if usage is not None:
        usage_object = SimpleNamespace(**{IN_FIELD: usage[0], OUT_FIELD: usage[1]})
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)],
        usage=usage_object,
    )


class Recorder:
    """Stands in for ``litellm.acompletion``: records the keyword arguments of every call."""

    def __init__(self, response: Any = None, error: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._response = response if response is not None else _completion()
        self._error = error

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    fake = Recorder()
    monkeypatch.setattr(litellm, "acompletion", fake)
    return fake


def _install(monkeypatch: pytest.MonkeyPatch, fake: Recorder) -> Recorder:
    monkeypatch.setattr(litellm, "acompletion", fake)
    return fake


async def _generate(request: ProviderGenerationRequest | None = None, key: str | None = SECRET_KEY):
    secret = None if key is None else SecretStr(key)
    return await LiteLlmProvider().generate(request or _request(), api_key=secret)


# --- request mapping ---


async def test_ac61_sends_exactly_the_effective_output_cap(recorder: Recorder) -> None:
    """AC-61 (adapter part), D-26, D-31: exactly max_output_units, never more, never a default."""
    await _generate(_request(max_output_units=321))
    (call,) = recorder.calls
    assert call[CAP_KEY] == 321
    assert LEGACY_CAP_KEY not in call


async def test_model_string_is_built_in_the_adapter_from_provider_and_model(
    recorder: Recorder,
) -> None:
    """INV-3: the provider-prefixed identifier exists only inside the adapter."""
    await _generate()
    assert recorder.calls[0]["model"] == f"{PROVIDER}/{MODEL}"


async def test_messages_are_passed_in_order_as_role_content_pairs(recorder: Recorder) -> None:
    await _generate()
    assert recorder.calls[0]["messages"] == [
        {"role": "system", "content": "synthetic system"},
        {"role": "user", "content": PROMPT_TEXT},
    ]


async def test_d25_json_schema_mode_sends_a_json_schema_response_format(recorder: Recorder) -> None:
    """D-25: json_schema mode carries the request's schema."""
    request = _request(response_mode="json_schema")
    await _generate(request)
    response_format = recorder.calls[0]["response_format"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["schema"] == request.response_schema
    assert response_format["json_schema"]["strict"] is True


async def test_d25_json_mode_sends_the_provider_json_mode_with_the_schema(
    recorder: Recorder,
) -> None:
    """D-25: json_mode asks for JSON output and still carries the request's schema."""
    request = _request(response_mode="json_mode")
    await _generate(request)
    response_format = recorder.calls[0]["response_format"]
    assert response_format["type"] == "json_object"
    assert response_format["response_schema"] == request.response_schema


async def test_d38_sends_the_lowest_thinking_level_and_no_numeric_budget(
    recorder: Recorder,
) -> None:
    """D-38 (CP-5): reasoning_effort minimal; no thinking parameter, no budget of any kind."""
    await _generate()
    call = recorder.calls[0]
    assert call["reasoning_effort"] == "minimal"
    assert "thinking" not in call
    assert not [key for key in call if "budget" in key]


async def test_timeout_is_the_request_timeout(recorder: Recorder) -> None:
    await _generate(_request(timeout_seconds=12.5))
    assert recorder.calls[0]["timeout"] == 12.5


async def test_inv24_no_tools_functions_or_tool_choice_and_no_streaming(recorder: Recorder) -> None:
    """INV-24, spec 11: nothing that could call a tool or stream leaves the adapter."""
    await _generate()
    call = recorder.calls[0]
    for forbidden in ("tools", "functions", "function_call", "tool_choice", "parallel_tool_calls"):
        assert forbidden not in call
    assert call.get("stream") in (None, False)


async def test_spec_10_3_litellm_retries_are_off(recorder: Recorder) -> None:
    """Spec 10.3: one attempt per call; the Router owns retries."""
    await _generate()
    assert recorder.calls[0]["num_retries"] == 0


async def test_d22_key_is_passed_explicitly_and_never_read_from_the_environment(
    recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-22: the key arrives through api_key; the environment is empty during the call."""
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "PERPLEXITY_API_KEY", "PERPLEXITYAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    await _generate(key=SECRET_KEY)
    assert recorder.calls[0]["api_key"] == SECRET_KEY


async def test_missing_key_is_refused_before_any_call(recorder: Recorder) -> None:
    """D-22, spec 10.3: no key means missing_credentials and no call."""
    with pytest.raises(ProviderCallError) as caught:
        await _generate(key=None)
    assert caught.value.kind is ProviderFailureKind.MISSING_CREDENTIALS
    assert recorder.calls == []


async def test_an_unsupported_provider_is_a_bad_request_and_makes_no_call(
    recorder: Recorder,
) -> None:
    """INV-4, spec 21: only the configured generation provider has an adapter path."""
    with pytest.raises(ProviderCallError) as caught:
        await _generate(_request(provider="synthetic-other"))
    assert caught.value.kind is ProviderFailureKind.BAD_REQUEST
    assert recorder.calls == []


# --- response mapping ---


async def test_response_maps_text_finish_reason_and_units(recorder: Recorder) -> None:
    """Units: prompt usage to input_units, completion usage to output_units (spec 12.1)."""
    response = await _generate()
    assert response.raw_text == '{"a": "b"}'
    assert response.finish_reason == "stop"
    assert (response.input_units, response.output_units) == (7, 11)


async def test_absent_usage_is_none_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, Recorder(_completion(usage=None)))
    response = await _generate()
    assert response.input_units is None and response.output_units is None


async def test_d38_reasoning_units_are_not_added_a_second_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-38: output_units is the provider's completion usage as reported, nothing added."""
    fake = _completion(usage=(7, 11))
    fake.usage.completion_tokens_details = SimpleNamespace(reasoning_tokens=5)
    _install(monkeypatch, Recorder(fake))
    assert (await _generate()).output_units == 11


@pytest.mark.parametrize("finish", ["length", "content_filter", "stop"])
async def test_finish_reason_is_passed_through_for_the_orchestrator(
    monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    """The orchestrator maps finish_reason; the adapter passes it through."""
    _install(monkeypatch, Recorder(_completion(finish=finish)))
    assert (await _generate()).finish_reason == finish


async def test_empty_content_becomes_an_empty_string(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, Recorder(_completion(text=None, finish="content_filter")))
    assert (await _generate()).raw_text == ""


# --- failure mapping (spec 10.3) ---

_REQUEST = httpx.Request("POST", "https://synthetic.invalid/")


def _response(status: int) -> httpx.Response:
    return httpx.Response(status, request=_REQUEST)


_CASES: list[tuple[str, Callable[[], BaseException], ProviderFailureKind]] = [
    (
        "timeout",
        lambda: litellm.Timeout(PROVIDER_TEXT, MODEL, PROVIDER),
        ProviderFailureKind.TIMEOUT,
    ),
    (
        "connection",
        lambda: litellm.APIConnectionError(PROVIDER_TEXT, PROVIDER, MODEL, request=_REQUEST),
        ProviderFailureKind.CONNECTION_ERROR,
    ),
    (
        "unavailable",
        lambda: litellm.ServiceUnavailableError(PROVIDER_TEXT, PROVIDER, MODEL),
        ProviderFailureKind.HTTP_5XX,
    ),
    (
        "internal",
        lambda: litellm.InternalServerError(PROVIDER_TEXT, PROVIDER, MODEL),
        ProviderFailureKind.HTTP_5XX,
    ),
    (
        "api-502",
        lambda: litellm.APIError(502, PROVIDER_TEXT, PROVIDER, MODEL, request=_REQUEST),
        ProviderFailureKind.HTTP_5XX,
    ),
    (
        "rate-limit",
        lambda: litellm.RateLimitError(PROVIDER_TEXT, PROVIDER, MODEL),
        ProviderFailureKind.RATE_LIMITED,
    ),
    (
        "auth-401",
        lambda: litellm.AuthenticationError(PROVIDER_TEXT, PROVIDER, MODEL),
        ProviderFailureKind.AUTH_FAILED,
    ),
    (
        "auth-403",
        lambda: litellm.PermissionDeniedError(PROVIDER_TEXT, PROVIDER, MODEL, _response(403)),
        ProviderFailureKind.AUTH_FAILED,
    ),
    (
        "bad-request",
        lambda: litellm.BadRequestError(PROVIDER_TEXT, MODEL, PROVIDER),
        ProviderFailureKind.BAD_REQUEST,
    ),
    (
        "not-found",
        lambda: litellm.NotFoundError(PROVIDER_TEXT, MODEL, PROVIDER),
        ProviderFailureKind.BAD_REQUEST,
    ),
    (
        "content-policy",
        lambda: litellm.ContentPolicyViolationError(PROVIDER_TEXT, MODEL, PROVIDER),
        ProviderFailureKind.CONTENT_REFUSED,
    ),
    ("unknown", lambda: RuntimeError(PROVIDER_TEXT), ProviderFailureKind.HTTP_5XX),
    ("builtin-timeout", lambda: TimeoutError(PROVIDER_TEXT), ProviderFailureKind.TIMEOUT),
    (
        "builtin-connection",
        lambda: ConnectionError(PROVIDER_TEXT),
        ProviderFailureKind.CONNECTION_ERROR,
    ),
]


@pytest.mark.parametrize(("name", "factory", "kind"), _CASES, ids=[case[0] for case in _CASES])
async def test_spec_10_3_each_failure_maps_to_one_kind_with_fixed_text(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    factory: Callable[[], BaseException],
    kind: ProviderFailureKind,
) -> None:
    """Spec 10.3, INV-18, D-E: fixed message, no provider text, no chained cause."""
    _install(monkeypatch, Recorder(error=factory()))
    with pytest.raises(ProviderCallError) as caught:
        await _generate()
    error = caught.value
    assert error.kind is kind
    assert str(error) == str(ProviderCallError(kind))
    assert PROVIDER_TEXT not in str(error) and PROVIDER_TEXT not in repr(error)
    assert error.__cause__ is None
    assert error.input_units is None and error.output_units is None


async def test_cancellation_propagates_and_is_never_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, Recorder(error=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await _generate()


async def test_inv18_no_secret_prompt_or_provider_text_in_log_records(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """INV-18: error paths leave no key, prompt or provider text in any captured log record."""
    caplog.set_level(logging.DEBUG)
    _install(monkeypatch, Recorder(error=litellm.RateLimitError(PROVIDER_TEXT, PROVIDER, MODEL)))
    with pytest.raises(ProviderCallError):
        await _generate()
    for secret in (SECRET_KEY, PROMPT_TEXT, PROVIDER_TEXT):
        assert secret not in caplog.text


def test_inv18_litellm_message_logging_and_callbacks_are_off() -> None:
    """INV-18: importing the adapter turns LiteLLM message logging and callbacks off."""
    assert litellm.turn_off_message_logging is True
    assert litellm.success_callback == []
    assert litellm.failure_callback == []
    assert litellm.callbacks == []
    assert litellm.input_callback == []
    assert litellm._async_input_callback == []
    assert litellm._async_success_callback == []
    assert litellm._async_failure_callback == []
    assert litellm.set_verbose is False


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(choices=[], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(message=None, finish_reason=None)], usage=None),
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="x"), finish_reason=None)],
            usage=None,
        ),
    ],
    ids=["no-choices", "no-message", "no-finish-reason"],
)
async def test_an_unusable_response_is_a_fixed_provider_error(
    monkeypatch: pytest.MonkeyPatch, response: Any
) -> None:
    """D-E: a malformed response is one fixed-text failure, never a raw exception."""
    _install(monkeypatch, Recorder(response=response))
    with pytest.raises(ProviderCallError) as caught:
        await _generate()
    assert caught.value.kind is ProviderFailureKind.HTTP_5XX
    assert caught.value.__cause__ is None
