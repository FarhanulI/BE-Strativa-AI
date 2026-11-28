"""T-028 checkpoint 1: the ``usage_source="estimated"`` log record (database, local Postgres).

Covers spec 12.1 (revision 13, CP-6): a unit the provider did not report is estimated by the
orchestrator with ``UnitEstimator`` and marked in the structured log; provider-reported usage stays
distinguishable; a failed call without usage settles at 0 and writes no such record. Also INV-14
(estimated units still settle and round up) and INV-18 (ids and fixed codes only, never content).

Written before the code: against the current orchestrator the estimated-record tests fail, because
nothing emits the record. Synthetic text only.

The record shape pinned here is the one proposed in T-028: event ``ai_platform.usage_estimated``
with exactly ``usage_source``, ``estimated_units`` (``input``, ``output`` or ``both``),
``request_id`` and ``usage_record_id``, plus the ``event`` and ``log_level`` keys structlog adds.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.ai_platform import (
    AiCallContext,
    AiProviderUnavailable,
    AiTaskName,
    AiTaskRequest,
    ScriptedResponse,
)
from app.ai_platform.failure_policy import ProviderFailureKind
from app.ai_platform.messages import build_generation_messages
from app.ai_platform.pricing import cost_micro_usd
from app.core import Settings
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.char_estimator import CharCountEstimator
from tests.helpers.orchestrator_db import VALID_OUTPUT_JSON, build_orchestrator

pytestmark = pytest.mark.db

TASK = AiTaskName.GENERATE_HOOK_VARIATIONS
INSTRUCTIONS = "synthetic instructions"
IN_UNITS, OUT_UNITS = 1000, 200
IN_PRICE, OUT_PRICE = 150_000, 600_000  # micro-USD per million units of the synthetic chat entry
SENTINEL = "SENTINEL-t028-must-never-reach-a-log"
EXPECTED_KEYS = {
    "event",
    "log_level",
    "usage_source",
    "estimated_units",
    "request_id",
    "usage_record_id",
}
ESTIMATED_EVENT = "ai_platform.usage_estimated"


@pytest.fixture
async def env(migrated_test_schema: Settings) -> AsyncIterator[AiDbEnv]:
    environment = build_env(migrated_test_schema)
    try:
        yield environment
    finally:
        try:
            async with environment.sessions() as session, session.begin():
                found = await session.execute(
                    text("SELECT id FROM ai_requests WHERE workspace_id = ANY(CAST(:w AS uuid[]))"),
                    {"w": environment.workspaces},
                )
                for (request_id,) in found.all():
                    if request_id not in environment.requests:
                        environment.requests.append(request_id)
            await environment.cleanup()
        finally:
            await environment.engine.dispose()


def _request(instructions: str = INSTRUCTIONS) -> AiTaskRequest:
    return AiTaskRequest(task=TASK, instructions=instructions, instructions_version="hooks.v3")


def _ctx(workspace_id: UUID) -> AiCallContext:
    return AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-t028")


async def _usage_rows(env: AiDbEnv, workspace_id: UUID) -> list[Any]:
    async with env.sessions() as session, session.begin():
        result = await session.execute(
            text("SELECT * FROM ai_usage_records WHERE workspace_id = :w ORDER BY attempt_no"),
            {"w": workspace_id},
        )
        return list(result.all())


def _estimated_records(records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [r for r in records if "usage_source" in r]


def _estimated_input(instructions: str = INSTRUCTIONS) -> int:
    messages, _ = build_generation_messages(instructions, [])
    return CharCountEstimator().estimate_messages(messages)


def _estimated_output(raw: str = VALID_OUTPUT_JSON) -> int:
    return CharCountEstimator().estimate_text(raw)


async def _run(env: AiDbEnv, scripted: ScriptedResponse, instructions: str = INSTRUCTIONS) -> Any:
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock(), script=[scripted])
    result = await orchestrator.run(_ctx(workspace_id), _request(instructions))
    return workspace_id, result


async def test_reported_usage_writes_no_estimated_record(env: AiDbEnv) -> None:
    """Spec 12.1: both units reported, so nothing is estimated and nothing is flagged."""
    with capture_logs() as records:
        workspace_id, result = await _run(
            env,
            ScriptedResponse.ok(VALID_OUTPUT_JSON, input_units=IN_UNITS, output_units=OUT_UNITS),
        )
    assert _estimated_records(records) == []
    (usage,) = await _usage_rows(env, workspace_id)
    assert (usage.input_units, usage.output_units) == (IN_UNITS, OUT_UNITS)
    assert usage.id == result.routing_id


@pytest.mark.parametrize(
    ("reported_input", "reported_output", "flagged"),
    [(None, OUT_UNITS, "input"), (IN_UNITS, None, "output"), (None, None, "both")],
    ids=["input-missing", "output-missing", "both-missing"],
)
async def test_missing_units_are_estimated_settled_and_flagged_once(
    env: AiDbEnv, reported_input: int | None, reported_output: int | None, flagged: str
) -> None:
    """Spec 12.1, INV-14: the estimate settles rounded up; one record names what was estimated."""
    scripted = ScriptedResponse.ok(
        VALID_OUTPUT_JSON, input_units=reported_input, output_units=reported_output
    )
    with capture_logs() as records:
        workspace_id, result = await _run(env, scripted)

    settled_input = _estimated_input() if reported_input is None else reported_input
    settled_output = _estimated_output() if reported_output is None else reported_output
    (usage,) = await _usage_rows(env, workspace_id)
    assert (usage.input_units, usage.output_units) == (settled_input, settled_output)
    assert usage.cost_micro_usd == (
        cost_micro_usd(settled_input, IN_PRICE) + cost_micro_usd(settled_output, OUT_PRICE)
    )
    assert usage.status == "succeeded"

    (record,) = _estimated_records(records)
    assert record["event"] == ESTIMATED_EVENT
    assert record["usage_source"] == "estimated"
    assert record["estimated_units"] == flagged
    assert record["request_id"] == str(result.request_id)
    assert record["usage_record_id"] == str(usage.id)


async def test_a_failed_call_without_usage_settles_at_zero_and_writes_no_record(
    env: AiDbEnv,
) -> None:
    """Spec 12.1: a failure without reported usage costs 0; nothing is estimated for it."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(
        env, env.clock(), script=[ScriptedResponse.fail(ProviderFailureKind.HTTP_5XX)]
    )
    with capture_logs() as records, pytest.raises(AiProviderUnavailable):
        await orchestrator.run(_ctx(workspace_id), _request())
    (usage,) = await _usage_rows(env, workspace_id)
    assert usage.status == "failed" and usage.cost_micro_usd == 0
    assert (usage.input_units, usage.output_units) == (0, 0)
    assert _estimated_records(records) == []


async def test_inv18_the_record_holds_ids_and_fixed_codes_only(
    env: AiDbEnv, caplog: pytest.LogCaptureFixture
) -> None:
    """INV-18: a sentinel in the instructions and in the completion never reaches a log record,
    and the record's keys are exactly the fixed set."""
    completion = json.dumps({"value": SENTINEL})
    with capture_logs() as records, caplog.at_level(logging.DEBUG):
        await _run(
            env,
            ScriptedResponse.ok(completion, input_units=None, output_units=None),
            instructions=f"synthetic {SENTINEL}",
        )
    (record,) = _estimated_records(records)
    assert set(record) == EXPECTED_KEYS
    assert SENTINEL not in json.dumps(records, default=str)
    assert SENTINEL not in caplog.text


async def test_reported_and_estimated_attempts_are_distinguishable_in_the_logs(
    env: AiDbEnv,
) -> None:
    """Spec 12.1: of two runs, only the estimated one is flagged, and the ids say which."""
    with capture_logs() as records:
        _, reported = await _run(
            env,
            ScriptedResponse.ok(VALID_OUTPUT_JSON, input_units=IN_UNITS, output_units=OUT_UNITS),
        )
        _, estimated = await _run(env, ScriptedResponse.ok(VALID_OUTPUT_JSON))
    (record,) = _estimated_records(records)
    assert record["request_id"] == str(estimated.request_id)
    assert record["request_id"] != str(reported.request_id)
