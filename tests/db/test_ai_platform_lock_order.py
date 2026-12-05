"""T-029 checkpoint 3: lock order under concurrency, with committed sessions (database).

Covers AC-58 and INV-32 (spec 12.3): concurrent fenced settlements, reaper abandon statements and
budget refusals run against the same request, usage and budget rows, over many iterations. No
deadlock and no serialization failure may occur, each settlement and each abandon applies at most
once (a record ends settled or abandoned, never both and never twice), and the reconciliation query
holds for the budget row afterwards (INV-13, INV-14).

The lock order is the request row, then the usage record, then the budget row. A fenced settlement
opens with an UPDATE of the request row (the fence), so it takes the request lock first; the abandon
and the refusal touch only usage and budget rows or only the budget row. Written before this
checkpoint's code: it exercises existing statements plus the fence, so it is expected to pass once
checkpoint 2 is in (it is the guard that the later reaper must keep green). Synthetic data only.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.ai_platform import AiCallContext, AiTaskName, AiTaskRequest
from app.ai_platform import request_repository as request_repo
from app.ai_platform.budget_coordinator import SettlementOutcome
from app.ai_platform.request_repository import LeaseFence
from app.core import Settings
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import build_orchestrator

pytestmark = pytest.mark.db

LABEL = "hooks.v3"
ESTIMATE = 5_000
SETTLED_COST = 3_000
LIMIT = 25_000_000
ROUNDS = 4
REQUESTS_PER_ROUND = 10
REFUSALS_PER_REQUEST = 2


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


async def _claimed_with_a_reservation(
    env: AiDbEnv, workspace_id: UUID, clock: Any, orchestrator: Any
) -> tuple[UUID, UUID, UUID]:
    """A claimed async request (epoch 1) holding one ``reserved`` record.

    Returns ``(request_id, usage_record_id, budget_row_id)``."""
    ctx = AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-lock")
    request = AiTaskRequest(
        task=AiTaskName.GENERATE_HOOK_VARIATIONS,
        instructions="synthetic",
        instructions_version=LABEL,
    )
    request_id = (await orchestrator.submit(ctx, request, idempotency_key=uuid4())).request_id
    async with env.sessions() as session, session.begin():
        assert (
            await request_repo.claim_async_request(
                session, request_id, worker_id="w1", now=clock.now(), lease_seconds=180
            )
            == 1
        )
    reservation = await env.coordinator(clock, LIMIT).reserve_for_call(
        "workspace", workspace_id, ESTIMATE, env.reservation_params(request_id, workspace_id)
    )
    if reservation.budget_row_id not in env.budget_rows:
        env.budget_rows.append(reservation.budget_row_id)
    return request_id, reservation.usage_record_id, reservation.budget_row_id


async def test_concurrent_settlements_abandons_and_refusals_never_deadlock(env: AiDbEnv) -> None:
    """AC-58, INV-32: per record one fenced settlement races one abandon, with refusals on the same
    budget row. Any exception (deadlock, serialization failure, lease error) fails the test."""
    workspace_id = await env.new_workspace()
    clock = env.clock()
    orchestrator, _ = build_orchestrator(env, clock)
    coordinator = env.coordinator(clock, LIMIT)
    settled_by: list[bool] = []
    abandoned_by: list[bool] = []
    budget_row_id: UUID | None = None

    for _round in range(ROUNDS):
        batch = [
            await _claimed_with_a_reservation(env, workspace_id, clock, orchestrator)
            for _ in range(REQUESTS_PER_ROUND)
        ]
        budget_row_id = batch[0][2]
        work: list[Any] = []
        for request_id, record_id, row_id in batch:
            fence = LeaseFence(request_id=request_id, worker_id="w1", epoch=1)
            work.append(
                coordinator.settle_call(
                    record_id,
                    row_id,
                    ESTIMATE,
                    SettlementOutcome(
                        outcome="succeeded",
                        input_units=10,
                        output_units=5,
                        cost_micro_usd=SETTLED_COST,
                    ),
                    LIMIT,
                    fence=fence,
                )
            )
            work.append(coordinator.abandon_call(record_id))
            work.extend(
                coordinator.refuse_for_call("workspace", workspace_id, "GENERATE_HOOK_VARIATIONS")
                for _ in range(REFUSALS_PER_REQUEST)
            )
        results = await asyncio.wait_for(asyncio.gather(*work), timeout=60)

        stride = 2 + REFUSALS_PER_REQUEST
        for index in range(len(batch)):
            settled_by.append(results[index * stride].flipped)
            abandoned_by.append(results[index * stride + 1])

    assert budget_row_id is not None
    total = ROUNDS * REQUESTS_PER_ROUND
    assert len(settled_by) == len(abandoned_by) == total
    assert all(s != a for s, a in zip(settled_by, abandoned_by, strict=True)), (
        "each record is settled XOR abandoned, never both, never neither"
    )

    row = await env.budget_row(budget_row_id)
    expected = sum(SETTLED_COST if s else ESTIMATE for s in settled_by)
    assert (row.reserved_micro_usd, row.spent_micro_usd) == (0, expected)
    async with env.sessions() as session, session.begin():
        ledger = (
            await session.execute(
                text(
                    "SELECT COALESCE(SUM(cost_micro_usd), 0), "
                    "count(*) FILTER (WHERE status = 'reserved') FROM ai_usage_records "
                    "WHERE scope = 'workspace' AND workspace_id = :w"
                ),
                {"w": workspace_id},
            )
        ).one()
    assert (ledger[0], ledger[1]) == (expected, 0), "the budget row equals its usage records"
