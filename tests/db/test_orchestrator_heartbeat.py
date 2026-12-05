"""T-029 checkpoint 3: the heartbeat loop and cancelling the provider call on a lost lease (DB).

Covers AC-42 (a 60 s heartbeat extends the lease to 180 s from now, measured on the injected clock),
AC-43 and INV-28 (a worker whose heartbeat updates 0 rows cancels its in-flight provider call,
performs no further state change, and leaves its ``reserved`` record for the reaper), INV-17 and
INV-22 (time comes only from ``FakeClock``).

Written before the code. Interface pinned here (decision D-G, to confirm with the owner):

* ``AiOrchestrator(..., heartbeat_poll_seconds: float = 1.0)``. The loop wakes every
  ``heartbeat_poll_seconds`` of real time only to look at the injected clock, and sends a heartbeat
  when the clock says at least ``heartbeat_seconds`` (60) passed since the last one. Time itself is
  never read from the system, so ``FakeClock`` drives it. ``build_orchestrator`` gains the same
  keyword;
* the loop runs only inside ``execute_request`` and stops when it returns;
* a lost lease cancels the run, ``execute_request`` returns normally, and the cancellation does NOT
  abandon the worker's own ``reserved`` record (spec 8.1: a fenced worker changes no state).

Synthetic text only.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.ai_platform import (
    AiCallContext,
    AiTaskName,
    AiTaskRequest,
    FakeAiProvider,
    ScriptedResponse,
)
from app.ai_platform.provider import ProviderGenerationRequest, ProviderGenerationResponse
from app.core import Settings
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import VALID_OUTPUT_JSON, build_orchestrator

pytestmark = pytest.mark.db

LABEL = "hooks.v3"
POLL = 0.05
LEASE = timedelta(seconds=180)
BEAT = timedelta(seconds=60)


class CancelAwareProvider(FakeAiProvider):
    """The fake provider that notes whether its call was cancelled while waiting."""

    cancelled = False

    async def generate(  # type: ignore[override]
        self, request: ProviderGenerationRequest, *, api_key: Any
    ) -> ProviderGenerationResponse:
        try:
            return await super().generate(request, api_key=api_key)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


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


def _slow(seconds: float) -> ScriptedResponse:
    return ScriptedResponse.ok(
        VALID_OUTPUT_JSON, input_units=1000, output_units=200, delay_seconds=seconds
    )


async def _submit(orchestrator: Any, workspace_id: UUID) -> UUID:
    ctx = AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-beat")
    request = AiTaskRequest(
        task=AiTaskName.GENERATE_HOOK_VARIATIONS,
        instructions="synthetic",
        instructions_version=LABEL,
    )
    return (await orchestrator.submit(ctx, request, idempotency_key=uuid4())).request_id


async def _wait_for_the_call(provider: FakeAiProvider) -> None:
    for _ in range(100):
        if provider.calls:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the provider call never started")


async def test_a_heartbeat_extends_the_lease_while_the_call_is_in_flight(env: AiDbEnv) -> None:
    """AC-42: 60 s of FakeClock time later the loop beats; the lease is 180 s from that moment."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    provider = CancelAwareProvider([_slow(1.0)])
    orchestrator, _ = build_orchestrator(env, clock, provider=provider, heartbeat_poll_seconds=POLL)
    request_id = await _submit(orchestrator, workspace_id)

    run = asyncio.create_task(orchestrator.execute_request(request_id, worker_id="w1"))
    await _wait_for_the_call(provider)
    claimed_at = clock.now()
    assert (await env.request_row(request_id)).heartbeat_at == claimed_at

    clock.advance(BEAT)
    await asyncio.sleep(0.3)

    row = await env.request_row(request_id)
    assert row.heartbeat_at == clock.now() and row.lease_expires_at == clock.now() + LEASE
    await run
    assert (await env.request_row(request_id)).status == "succeeded"


async def test_no_heartbeat_is_sent_before_the_interval_has_passed(env: AiDbEnv) -> None:
    """AC-42: 59 s on the clock is not enough; the heartbeat column does not move."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    provider = CancelAwareProvider([_slow(0.8)])
    orchestrator, _ = build_orchestrator(env, clock, provider=provider, heartbeat_poll_seconds=POLL)
    request_id = await _submit(orchestrator, workspace_id)

    run = asyncio.create_task(orchestrator.execute_request(request_id, worker_id="w1"))
    await _wait_for_the_call(provider)
    claimed_at = clock.now()
    clock.advance(BEAT - timedelta(seconds=1))
    await asyncio.sleep(0.25)

    assert (await env.request_row(request_id)).heartbeat_at == claimed_at
    await run


async def test_a_lost_lease_cancels_the_provider_call_and_changes_nothing(env: AiDbEnv) -> None:
    """AC-43, INV-28: another worker took the request (epoch 2). At its next heartbeat worker A
    updates 0 rows, cancels its in-flight call and returns at once. Its ``reserved`` record is left
    for the reaper, it publishes no event and it leaves worker B's lease untouched."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    provider = CancelAwareProvider([_slow(30.0)])  # far longer than the test waits
    orchestrator, _ = build_orchestrator(env, clock, provider=provider, heartbeat_poll_seconds=POLL)
    request_id = await _submit(orchestrator, workspace_id)

    run = asyncio.create_task(orchestrator.execute_request(request_id, worker_id="w1"))
    await _wait_for_the_call(provider)
    takeover = clock.now() + LEASE  # worker B's claim, written the way the claim statement would
    async with env.sessions() as session, session.begin():
        await session.execute(
            text(
                "UPDATE ai_requests SET lease_owner = 'w2', lease_epoch = 2, "
                "lease_expires_at = :exp WHERE id = :id"
            ),
            {"id": request_id, "exp": takeover},
        )
    clock.advance(BEAT)  # A's next heartbeat is now due

    await asyncio.wait_for(run, timeout=3.0)  # returns normally, far before the 30 s call ends

    assert provider.cancelled is True, "the in-flight provider call was cancelled"
    row = await env.request_row(request_id)
    assert (row.status, row.lease_owner, row.lease_epoch) == ("running", "w2", 2)
    assert row.lease_expires_at == takeover and row.completed_at is None
    async with env.sessions() as session, session.begin():
        usage = (
            await session.execute(
                text("SELECT status, cost_micro_usd FROM ai_usage_records WHERE request_id = :id"),
                {"id": request_id},
            )
        ).all()
    assert [u.status for u in usage] == ["reserved"], "A neither settles nor abandons its record"
    assert [e.event_type for e in await env.events(request_id)] == ["ai.request_queued"]


async def test_the_heartbeat_stops_when_the_execution_ends(env: AiDbEnv) -> None:
    """INV-17: no stray loop keeps a finished request's lease alive."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    provider = CancelAwareProvider([_slow(0.0)])
    orchestrator, _ = build_orchestrator(env, clock, provider=provider, heartbeat_poll_seconds=POLL)
    request_id = await _submit(orchestrator, workspace_id)
    await orchestrator.execute_request(request_id, worker_id="w1")
    before = await env.request_row(request_id)

    clock.advance(BEAT * 3)
    await asyncio.sleep(0.25)

    after = await env.request_row(request_id)
    assert (after.heartbeat_at, after.lease_owner, after.status) == (
        before.heartbeat_at,
        None,
        "succeeded",
    )
