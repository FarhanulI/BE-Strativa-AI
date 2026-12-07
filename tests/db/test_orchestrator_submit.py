"""T-029 checkpoint 1: ``AiOrchestrator.submit`` (database, local Postgres).

Covers AC-39 (the ``submit`` part: the row and ``ai.request_queued`` in one transaction, replay with
the same key and fingerprint, ``Conflict`` for a different fingerprint, two ``run`` calls stay
separate), AC-40 (the advisory budget pre-check, D-14), the AC-62 idempotency clause (the same key
with a different label, or with and without a label, raises ``Conflict``) and INV-18 (no content in
the event). The consumer, the handler and the lease are checkpoint 2 and are not tested here.

Written before the code. Interface pinned here (to confirm with the owner):
``await orchestrator.submit(ctx, request, idempotency_key=UUID) -> AiRequestStatus``; the queued
row has ``mode='async'``, ``status='queued'``, ``queued_at`` set, a 64-character
``request_fingerprint``, the given ``idempotency_key``, ``input_payload`` stored,
``lease_epoch = 0`` and no usage row; one ``ai.request_queued`` outbox event per request carries
at least the keys ``task``, ``output_schema_name`` and ``output_schema_version`` (plus the base
event fields the envelope adds) and never the prompt. Synthetic text only.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.ai_platform import (
    AiBudgetExceeded,
    AiCallContext,
    AiTaskName,
    AiTaskRequest,
    ScriptedResponse,
)
from app.core import Conflict, Settings
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import VALID_OUTPUT_JSON, build_orchestrator

pytestmark = pytest.mark.db

TASK = AiTaskName.GENERATE_HOOK_VARIATIONS
LABEL = "hooks.v3"
INSTRUCTIONS = "synthetic instructions"
SENTINEL = "SENTINEL-SUBMIT-PROMPT-7f3a"
# The estimate of the request below is a few hundred micro-USD; this limit is far below it.
TINY_BUDGET_USD = "0.0001"
EVENT_PAYLOAD_KEYS = {"task", "output_schema_name", "output_schema_version"}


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


def _request(instructions: str = INSTRUCTIONS, label: str | None = LABEL) -> AiTaskRequest:
    return AiTaskRequest(task=TASK, instructions=instructions, instructions_version=label)


def _ctx(workspace_id: UUID) -> AiCallContext:
    return AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-t029")


async def _rows(env: AiDbEnv, workspace_id: UUID) -> list[Any]:
    async with env.sessions() as session, session.begin():
        result = await session.execute(
            text("SELECT * FROM ai_requests WHERE workspace_id = :w ORDER BY created_at"),
            {"w": workspace_id},
        )
        return list(result.all())


async def _count(env: AiDbEnv, sql: str, workspace_id: UUID) -> int:
    async with env.sessions() as session, session.begin():
        return int((await session.execute(text(sql), {"w": workspace_id})).scalar_one())


async def _nothing_reserved_or_used(env: AiDbEnv, workspace_id: UUID) -> None:
    usage = await _count(
        env, "SELECT count(*) FROM ai_usage_records WHERE workspace_id = :w", workspace_id
    )
    reserved = await _count(
        env,
        "SELECT COALESCE(SUM(reserved_micro_usd), 0) FROM ai_budget_periods "
        "WHERE workspace_id = :w",
        workspace_id,
    )
    assert usage == 0, "no usage row"
    assert reserved == 0, "nothing reserved"


async def test_submit_persists_the_queued_row_and_one_event(env: AiDbEnv) -> None:
    """AC-39: one transaction stores the row and ``ai.request_queued``; INV-18: no content."""
    workspace_id = await env.new_workspace()
    orchestrator, provider = build_orchestrator(env, env.clock())
    key = uuid4()

    status = await orchestrator.submit(
        _ctx(workspace_id), _request(instructions=SENTINEL), idempotency_key=key
    )

    assert status.status == "queued" and status.task is TASK and status.error_code is None
    assert (status.usage.input_units, status.usage.output_units, status.usage.cost_micro_usd) == (
        0,
        0,
        0,
    )
    (row,) = await _rows(env, workspace_id)
    assert row.id == status.request_id
    assert row.mode == "async" and row.status == "queued" and row.scope == "workspace"
    assert row.idempotency_key == key and len(row.request_fingerprint) == 64
    assert row.queued_at is not None and row.started_at is None and row.completed_at is None
    assert row.input_payload is not None and row.output_payload is None
    assert row.lease_epoch == 0 and row.lease_owner is None and row.attempt_count == 0
    assert row.instructions_version == LABEL
    await _nothing_reserved_or_used(env, workspace_id)
    assert provider.calls == (), "submit makes no provider call"

    (event,) = await env.events(row.id)
    assert event.event_type == "ai.request_queued" and event.workspace_id == workspace_id
    assert set(event.payload) >= EVENT_PAYLOAD_KEYS
    assert event.payload["task"] == TASK.value
    assert SENTINEL not in json.dumps(event.payload, default=str)
    assert "token" not in " ".join(event.payload)


async def test_replay_with_the_same_key_and_fingerprint_returns_the_same_request(
    env: AiDbEnv,
) -> None:
    """AC-39: the same key and fingerprint returns the stored request (one row, one event)."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    key = uuid4()

    first = await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=key)
    second = await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=key)

    assert second.request_id == first.request_id
    rows = await _rows(env, workspace_id)
    assert len(rows) == 1
    assert len(await env.events(first.request_id)) == 1


@pytest.mark.parametrize(
    ("instructions", "label"),
    [
        pytest.param("different synthetic instructions", LABEL, id="different-fingerprint"),
        pytest.param(INSTRUCTIONS, "hooks.v4", id="different-label"),
        pytest.param(INSTRUCTIONS, None, id="label-removed"),
    ],
)
async def test_the_same_key_with_another_fingerprint_or_label_raises_conflict(
    env: AiDbEnv, instructions: str, label: str | None
) -> None:
    """AC-39 (fingerprint) and AC-62 (label): ``Conflict``, and nothing new is stored."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    key = uuid4()
    first = await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=key)

    with pytest.raises(Conflict):
        await orchestrator.submit(
            _ctx(workspace_id), _request(instructions, label), idempotency_key=key
        )

    (row,) = await _rows(env, workspace_id)
    assert row.id == first.request_id
    assert len(await env.events(first.request_id)) == 1


async def test_two_submits_with_different_keys_make_two_requests(env: AiDbEnv) -> None:
    """AC-39: identical input under different keys is two requests (no deduplication)."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())

    first = await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=uuid4())
    second = await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=uuid4())

    assert first.request_id != second.request_id
    assert len(await _rows(env, workspace_id)) == 2


async def test_two_run_calls_with_identical_input_stay_separate(env: AiDbEnv) -> None:
    """AC-39: ``run`` takes no key, so two identical calls create two requests."""
    workspace_id = await env.new_workspace()
    ok = ScriptedResponse.ok(VALID_OUTPUT_JSON, input_units=100, output_units=20)
    orchestrator, _ = build_orchestrator(env, env.clock(), script=[ok, ok])

    first = await orchestrator.run(_ctx(workspace_id), _request())
    second = await orchestrator.run(_ctx(workspace_id), _request())

    assert first.request_id != second.request_id
    rows = await _rows(env, workspace_id)
    assert len(rows) == 2 and all(row.mode == "sync" for row in rows)


async def test_a_budget_below_the_cheapest_estimate_refuses_submit_cleanly(env: AiDbEnv) -> None:
    """AC-40 (D-14): ``AiBudgetExceeded``, no row, no event, nothing reserved."""
    workspace_id = await env.new_workspace()
    orchestrator, provider = build_orchestrator(env, env.clock(), budget_usd=TINY_BUDGET_USD)

    with pytest.raises(AiBudgetExceeded):
        await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=uuid4())

    assert await _rows(env, workspace_id) == []
    assert (
        await _count(
            env,
            "SELECT count(*) FROM outbox_events WHERE workspace_id = :w "
            "AND event_type = 'ai.request_queued'",
            workspace_id,
        )
        == 0
    )
    await _nothing_reserved_or_used(env, workspace_id)
    assert provider.calls == ()


async def test_a_replay_of_an_existing_key_skips_the_pre_check(env: AiDbEnv) -> None:
    """AC-40: a replay returns the stored request even when the budget has since run out."""
    workspace_id = await env.new_workspace()
    key = uuid4()
    funded, _ = build_orchestrator(env, env.clock())
    first = await funded.submit(_ctx(workspace_id), _request(), idempotency_key=key)

    broke, _ = build_orchestrator(env, env.clock(), budget_usd=TINY_BUDGET_USD)
    replay = await broke.submit(_ctx(workspace_id), _request(), idempotency_key=key)

    assert replay.request_id == first.request_id
    assert len(await _rows(env, workspace_id)) == 1


async def test_a_non_budget_router_outcome_does_not_block_submit(env: AiDbEnv) -> None:
    """AC-40: with no provider key the call would end ``provider_not_configured`` at execution, but
    ``submit`` accepts it (only the budget step can refuse at ``submit``)."""
    workspace_id = await env.new_workspace()
    orchestrator, provider = build_orchestrator(env, env.clock(), key=None)

    status = await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=uuid4())

    assert status.status == "queued"
    (row,) = await _rows(env, workspace_id)
    assert row.status == "queued" and row.error_code is None
    await _nothing_reserved_or_used(env, workspace_id)
    assert provider.calls == ()
