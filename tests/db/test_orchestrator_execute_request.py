"""T-029 checkpoint 2: the async claim, heartbeat, fencing and ``execute_request`` (database).

Covers AC-41 (terminal state, one completion event, a redelivered job is a no-op, a job racing a
live lease returns without effect), AC-42 (claim sets a 180 s lease and epoch 1, a 60 s heartbeat
extends it, another worker claims only after it lapses), AC-43 and INV-28 (a stale worker's
heartbeat, settlement and completion change nothing, also with the same worker identity), AC-44
(no usable key ends ``provider_not_configured`` without retry), AC-40 (budget consumed between
``submit`` and execution ends ``failed``), INV-16 and INV-18. Time comes only from ``FakeClock``.

Written before the code. Interface pinned here (to confirm with the owner):

* ``request_repository.claim_async_request(session, request_id, *, worker_id, now, lease_seconds)
  -> int | None`` (the new ``lease_epoch``; ``None`` when zero rows matched) and
  ``request_repository.heartbeat_async_request(session, request_id, *, worker_id, epoch, now,
  lease_seconds) -> bool``;
* ``await orchestrator.execute_request(request_id, *, worker_id) -> None``: claims, runs the
  existing attempt and repair logic under the fence, completes in one fenced transaction, publishes
  ``ai.request_completed`` or ``ai.request_failed`` once, and returns normally in every case above
  (it raises only on infrastructure failures);
* a fenced worker never settles its own ``reserved`` usage record, and a later claim numbers its
  attempts after the existing usage records (attempt 2 after a fenced attempt 1).

The queue consumer and the reaper handler are checkpoint 3. Synthetic text only.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.ai_platform import (
    AiCallContext,
    AiTaskName,
    AiTaskRequest,
    ScriptedResponse,
)
from app.ai_platform import request_repository as request_repo
from app.ai_platform.orchestrator import AiOrchestrator
from app.core import FakeClock, Settings
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import VALID_OUTPUT_JSON, build_orchestrator

pytestmark = pytest.mark.db

TASK = AiTaskName.GENERATE_HOOK_VARIATIONS
LABEL = "hooks.v3"
SENTINEL = "SENTINEL-EXECUTE-9c1d"
TINY_BUDGET_USD = "0.0001"
LEASE = timedelta(seconds=180)
HEARTBEAT = timedelta(seconds=60)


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


def _request(instructions: str = "synthetic instructions") -> AiTaskRequest:
    return AiTaskRequest(task=TASK, instructions=instructions, instructions_version=LABEL)


def _ok(raw: str = VALID_OUTPUT_JSON, delay: float = 0.0) -> ScriptedResponse:
    return ScriptedResponse.ok(raw, input_units=1000, output_units=200, delay_seconds=delay)


async def _submit(
    env: AiDbEnv, orchestrator: AiOrchestrator, workspace_id: UUID, instructions: str | None = None
) -> UUID:
    ctx = AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-t029")
    request = _request() if instructions is None else _request(instructions)
    return (await orchestrator.submit(ctx, request, idempotency_key=uuid4())).request_id


async def _row(env: AiDbEnv, request_id: UUID) -> Any:
    async with env.sessions() as session, session.begin():
        return (
            await session.execute(
                text("SELECT * FROM ai_requests WHERE id = :id"), {"id": request_id}
            )
        ).one()


async def _usage(env: AiDbEnv, request_id: UUID) -> list[Any]:
    async with env.sessions() as session, session.begin():
        result = await session.execute(
            text("SELECT * FROM ai_usage_records WHERE request_id = :id ORDER BY attempt_no"),
            {"id": request_id},
        )
        return list(result.all())


async def _events(env: AiDbEnv, request_id: UUID, event_type: str) -> list[Any]:
    return [e for e in await env.events(request_id) if e.event_type == event_type]


async def _claim(env: AiDbEnv, request_id: UUID, worker: str, clock: FakeClock) -> int | None:
    async with env.sessions() as session, session.begin():
        return await request_repo.claim_async_request(
            session, request_id, worker_id=worker, now=clock.now(), lease_seconds=180
        )


async def _beat(env: AiDbEnv, request_id: UUID, worker: str, epoch: int, clock: FakeClock) -> bool:
    async with env.sessions() as session, session.begin():
        return await request_repo.heartbeat_async_request(
            session, request_id, worker_id=worker, epoch=epoch, now=clock.now(), lease_seconds=180
        )


# ---- claim and heartbeat (AC-42) ----------------------------------------------------------------


async def test_the_claim_sets_a_180_second_lease_and_epoch_one(env: AiDbEnv) -> None:
    """AC-42: the conditional claim, the lease and the attempt count."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, _ = build_orchestrator(env, clock)
    request_id = await _submit(env, orchestrator, workspace_id)

    assert await _claim(env, request_id, "w1", clock) == 1

    row = await _row(env, request_id)
    assert row.status == "running" and row.lease_owner == "w1" and row.lease_epoch == 1
    assert row.lease_expires_at == clock.now() + LEASE and row.attempt_count == 1
    assert await _claim(env, request_id, "w2", clock) is None, "a live lease cannot be claimed"


async def test_a_heartbeat_extends_the_lease_and_a_lapsed_lease_can_be_claimed(
    env: AiDbEnv,
) -> None:
    """AC-42: a 60 s heartbeat extends to 180 s from now; after 180 s without one, epoch 2."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, _ = build_orchestrator(env, clock)
    request_id = await _submit(env, orchestrator, workspace_id)
    assert await _claim(env, request_id, "w1", clock) == 1

    clock.advance(HEARTBEAT)
    assert await _beat(env, request_id, "w1", 1, clock) is True
    assert (await _row(env, request_id)).lease_expires_at == clock.now() + LEASE

    clock.advance(LEASE + timedelta(seconds=1))
    assert await _claim(env, request_id, "w2", clock) == 2
    assert (await _row(env, request_id)).attempt_count == 2


@pytest.mark.parametrize(
    ("worker", "epoch"),
    [
        pytest.param("w1", 1, id="same-identity-stale-epoch"),
        pytest.param("w2", 1, id="other-identity-stale-epoch"),
    ],
)
async def test_a_stale_workers_heartbeat_affects_nothing(
    env: AiDbEnv, worker: str, epoch: int
) -> None:
    """AC-43, INV-28: after another claim (epoch 2) the epoch-1 heartbeat updates 0 rows."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, _ = build_orchestrator(env, clock)
    request_id = await _submit(env, orchestrator, workspace_id)
    assert await _claim(env, request_id, "w1", clock) == 1
    clock.advance(LEASE + timedelta(seconds=1))
    assert await _claim(env, request_id, "w1", clock) == 2
    before = await _row(env, request_id)

    assert await _beat(env, request_id, worker, epoch, clock) is False

    after = await _row(env, request_id)
    assert (after.lease_epoch, after.lease_expires_at, after.heartbeat_at) == (
        before.lease_epoch,
        before.lease_expires_at,
        before.heartbeat_at,
    )


# ---- execution (AC-41, INV-16) ------------------------------------------------------------------


async def test_execution_ends_succeeded_with_one_completion_event(env: AiDbEnv) -> None:
    """AC-41: terminal state, stored output, totals, lease cleared, one ``ai.request_completed``."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, provider = build_orchestrator(env, clock, script=[_ok()])
    request_id = await _submit(env, orchestrator, workspace_id)

    await orchestrator.execute_request(request_id, worker_id="w1")

    row = await _row(env, request_id)
    assert row.status == "succeeded" and row.error_code is None and row.completed_at is not None
    assert row.output_payload == json.loads(VALID_OUTPUT_JSON)
    assert row.lease_owner is None and row.lease_expires_at is None
    assert (row.input_units, row.output_units) == (1000, 200) and row.cost_micro_usd > 0
    (usage,) = await _usage(env, request_id)
    assert usage.status == "succeeded" and usage.cost_micro_usd == row.cost_micro_usd
    (event,) = await _events(env, request_id, "ai.request_completed")
    assert event.payload["cost_micro_usd"] == row.cost_micro_usd and event.payload["attempts"] == 1
    assert len(provider.calls) == 1


async def test_a_redelivered_job_is_a_no_op_without_a_second_call(env: AiDbEnv) -> None:
    """AC-41, INV-16: the second delivery makes no provider call, no event and no new record."""
    workspace_id = await env.new_workspace()
    orchestrator, provider = build_orchestrator(env, env.clock(), script=[_ok(), _ok()])
    request_id = await _submit(env, orchestrator, workspace_id)
    await orchestrator.execute_request(request_id, worker_id="w1")
    before = await _row(env, request_id)

    await orchestrator.execute_request(request_id, worker_id="w2")

    assert len(provider.calls) == 1
    assert len(await _usage(env, request_id)) == 1
    assert len(await _events(env, request_id, "ai.request_completed")) == 1
    after = await _row(env, request_id)
    assert (after.status, after.cost_micro_usd, after.attempt_count) == (
        before.status,
        before.cost_micro_usd,
        before.attempt_count,
    )


async def test_a_job_racing_a_live_lease_returns_without_effect(env: AiDbEnv) -> None:
    """AC-41: another worker holds a live lease, so the handler returns and changes nothing."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, provider = build_orchestrator(env, clock, script=[_ok()])
    request_id = await _submit(env, orchestrator, workspace_id)
    assert await _claim(env, request_id, "w1", clock) == 1
    before = await _row(env, request_id)

    await orchestrator.execute_request(request_id, worker_id="w2")

    after = await _row(env, request_id)
    assert (after.status, after.lease_owner, after.lease_epoch, after.attempt_count) == (
        before.status,
        before.lease_owner,
        before.lease_epoch,
        before.attempt_count,
    )
    assert provider.calls == () and await _usage(env, request_id) == []


async def test_invalid_output_ends_failed_with_one_failure_event(env: AiDbEnv) -> None:
    """AC-41: a schema failure is terminal, the handler returns, one ``ai.request_failed``."""
    workspace_id = await env.new_workspace()
    bad = _ok("not json")
    orchestrator, _ = build_orchestrator(env, env.clock(), script=[bad, bad, bad])
    request_id = await _submit(env, orchestrator, workspace_id)

    await orchestrator.execute_request(request_id, worker_id="w1")

    row = await _row(env, request_id)
    assert row.status == "failed" and row.error_code is not None and row.output_payload is None
    (event,) = await _events(env, request_id, "ai.request_failed")
    assert event.payload["error_code"] == row.error_code
    assert await _events(env, request_id, "ai.request_completed") == []


# ---- missing credentials and budget at execution (AC-44, AC-40) ---------------------------------


async def test_missing_credentials_end_the_request_without_a_reservation_or_a_call(
    env: AiDbEnv,
) -> None:
    """AC-44: ``provider_not_configured``, one ``ai.request_failed`` with zero attempts and cost."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, provider = build_orchestrator(env, clock, key=None)
    request_id = await _submit(env, orchestrator, workspace_id)

    await orchestrator.execute_request(request_id, worker_id="w1")
    await orchestrator.execute_request(request_id, worker_id="w1")  # the redelivery

    row = await _row(env, request_id)
    assert row.status == "failed" and row.error_code == "provider_not_configured"
    assert provider.calls == () and await _usage(env, request_id) == []
    (event,) = await _events(env, request_id, "ai.request_failed")
    assert event.payload["attempts"] == 0 and event.payload["cost_micro_usd"] == 0
    assert event.payload["error_code"] == "provider_not_configured"
    async with env.sessions() as session, session.begin():
        reserved = (
            await session.execute(
                text(
                    "SELECT COALESCE(SUM(reserved_micro_usd), 0) FROM ai_budget_periods "
                    "WHERE workspace_id = :w"
                ),
                {"w": workspace_id},
            )
        ).scalar_one()
    assert reserved == 0


async def test_a_budget_consumed_after_submit_ends_the_request_budget_exceeded(
    env: AiDbEnv,
) -> None:
    """AC-40: the reservation is the authority, so execution ends ``failed`` ``budget_exceeded``."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    funded, _ = build_orchestrator(env, clock)
    request_id = await _submit(env, funded, workspace_id)
    broke, provider = build_orchestrator(env, clock, budget_usd=TINY_BUDGET_USD, script=[_ok()])

    await broke.execute_request(request_id, worker_id="w1")

    row = await _row(env, request_id)
    assert row.status == "failed" and row.error_code == "budget_exceeded"
    assert provider.calls == () and await _usage(env, request_id) == []
    (event,) = await _events(env, request_id, "ai.request_failed")
    assert event.payload["attempts"] == 0 and event.payload["cost_micro_usd"] == 0


# ---- fencing (AC-43, INV-28) --------------------------------------------------------------------


async def test_a_fenced_worker_changes_nothing_and_the_new_claim_completes_once(
    env: AiDbEnv,
) -> None:
    """AC-43, INV-28: worker A is mid-call when its lease lapses and worker B claims (epoch 2), with
    the same worker identity. A's settlement and completion affect 0 rows; B finishes normally."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, provider = build_orchestrator(
        env,
        clock,
        script=[_ok(delay=0.6), _ok()],  # call 1 is A (slow), call 2 is B
    )
    request_id = await _submit(env, orchestrator, workspace_id)

    first = asyncio.create_task(orchestrator.execute_request(request_id, worker_id="w1"))
    await asyncio.sleep(0.2)  # A has claimed, reserved and is inside its provider call
    assert (await _row(env, request_id)).lease_epoch == 1
    clock.advance(LEASE + timedelta(seconds=1))
    await orchestrator.execute_request(request_id, worker_id="w1")  # B, the same identity
    await first  # A returns normally, with no further state change

    row = await _row(env, request_id)
    assert row.status == "succeeded" and row.lease_epoch == 2 and row.lease_owner is None
    assert len(provider.calls) == 2
    usage = await _usage(env, request_id)
    assert [u.status for u in usage] == ["reserved", "succeeded"], "A's record stays reserved"
    assert [u.attempt_no for u in usage] == [1, 2]
    assert (row.input_units, row.output_units, row.cost_micro_usd) == (
        usage[1].input_units,
        usage[1].output_units,
        usage[1].cost_micro_usd,
    ), "the totals are B's only"
    assert len(await _events(env, request_id, "ai.request_completed")) == 1


# ---- privacy (INV-18) ---------------------------------------------------------------------------


async def test_no_content_reaches_logs_events_or_error_codes(
    env: AiDbEnv, caplog: pytest.LogCaptureFixture
) -> None:
    """INV-18, INV-19: a sentinel in the prompt and the completion appears in no log or event."""
    workspace_id = await env.new_workspace()
    completion = json.dumps({"value": SENTINEL})
    orchestrator, _ = build_orchestrator(env, env.clock(), script=[_ok(completion)])
    with capture_logs() as records, caplog.at_level(logging.DEBUG):
        request_id = await _submit(env, orchestrator, workspace_id, instructions=SENTINEL)
        await orchestrator.execute_request(request_id, worker_id="w1")

    row = await _row(env, request_id)
    assert row.status == "succeeded"
    seen = json.dumps(records, default=str) + caplog.text
    for event in await env.events(request_id):
        seen += json.dumps(event.payload, default=str)
    assert SENTINEL not in seen
    assert not any(
        "token" in key for event in await env.events(request_id) for key in event.payload
    )
