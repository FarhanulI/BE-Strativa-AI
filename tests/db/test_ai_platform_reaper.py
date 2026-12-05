"""T-029 checkpoint 3: ``ai_platform.reap_stale_requests`` v1, called directly (database).

Covers spec 8.2 and AC-42 (the reaper re-enqueues a lapsed lease, or fails it with
``execution_abandoned`` after 5 attempts), AC-37 (a stale ``reserved`` record becomes ``abandoned``
at its estimate in one statement, the budget row still equals its usage records), AC-45 (the sync
reaper clauses, 419 s versus 421 s), INV-14, INV-28 (the failing update cannot overwrite a newer
claim) and idempotency per bucket. Time comes only from ``FakeClock``; the handler is called
directly, never through the cron CLI (decision D-A (a), no cron CLI in this task).

Written before the code. Interface pinned here (decision D-G, to confirm with the owner):

* new module ``app/ai_platform/reaper.py``: ``AiReaper(sessions, config, clock, budgets, queue)``
  with ``await reaper.reap_stale_requests(bucket: str) -> ReapSummary``. ``ReapSummary`` is a
  frozen dataclass of counts: ``requeued_expired``, ``requeued_queued``, ``failed_expired``,
  ``failed_sync``, ``abandoned_records``. ``queue`` needs only ``enqueue(JobEnvelope)``;
* ``request_repository.fail_expired_request(session, request_id, *, epoch, lease_expires_at, now)
  -> AsyncCompletion | None`` is the one conditional statement the reaper uses to end a request: it
  matches only the claim the reaper read (spec 8.2), clears the lease, and the caller publishes
  ``ai.request_failed`` in the same transaction only when it returned a value;
* ``jobs.register_ai_jobs(registry, orchestrator, *, worker_id, reaper=None)`` also registers
  ``ai_platform.reap_stale_requests`` v1 when a reaper is given; its payload is ``{"bucket": ...}``.

Synthetic text only.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.ai_platform import AiCallContext, AiTaskName, AiTaskRequest
from app.ai_platform import request_repository as request_repo
from app.core import FakeClock, Settings
from app.jobs_workers import JobEnvelope, JobRegistry
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import build_orchestrator, build_reaper

pytestmark = pytest.mark.db


class _LazyJobs:
    """``app.ai_platform.jobs`` resolved on first use, so the red run fails test by test."""

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("app.ai_platform.jobs"), name)


ai_jobs = _LazyJobs()

LABEL = "hooks.v3"
ESTIMATE = 5_000
BUCKET = "2200-06-15T12:00:00+00:00"


class RecordingQueue:
    def __init__(self) -> None:
        self.jobs: list[JobEnvelope] = []

    async def enqueue(self, job: JobEnvelope) -> str:
        self.jobs.append(job)
        return f"{len(self.jobs)}-0"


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


async def _queued(env: AiDbEnv, clock: FakeClock) -> tuple[UUID, UUID]:
    """A submitted (queued) async request. Returns ``(workspace_id, request_id)``."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, clock)
    ctx = AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-reap")
    request = AiTaskRequest(
        task=AiTaskName.GENERATE_HOOK_VARIATIONS,
        instructions="synthetic",
        instructions_version=LABEL,
    )
    status = await orchestrator.submit(ctx, request, idempotency_key=uuid4())
    return workspace_id, status.request_id


async def _claimed(env: AiDbEnv, clock: FakeClock) -> tuple[UUID, UUID, int]:
    """A request claimed by ``w1`` at the current clock. Returns ``(workspace, request, epoch)``."""
    workspace_id, request_id = await _queued(env, clock)
    async with env.sessions() as session, session.begin():
        epoch = await request_repo.claim_async_request(
            session, request_id, worker_id="w1", now=clock.now(), lease_seconds=180
        )
    assert epoch == 1
    return workspace_id, request_id, epoch


async def _reserve(
    env: AiDbEnv, clock: FakeClock, workspace_id: UUID, request_id: UUID
) -> tuple[UUID, UUID]:
    """One ``reserved`` record on the request. Returns ``(usage_record_id, budget_row_id)``."""
    result = await env.coordinator(clock, 25_000_000).reserve_for_call(
        "workspace", workspace_id, ESTIMATE, env.reservation_params(request_id, workspace_id)
    )
    env.budget_rows.append(result.budget_row_id)
    return result.usage_record_id, result.budget_row_id


async def _usage(env: AiDbEnv, record_id: UUID) -> Any:
    async with env.sessions() as session, session.begin():
        return (
            await session.execute(
                text("SELECT * FROM ai_usage_records WHERE id = :id"), {"id": record_id}
            )
        ).one()


async def _events(env: AiDbEnv, request_id: UUID, event_type: str) -> list[Any]:
    return [e for e in await env.events(request_id) if e.event_type == event_type]


async def _budget_matches_usage(env: AiDbEnv, budget_row_id: UUID) -> bool:
    """The reconciliation query: ``spent`` equals the usage costs and nothing is left reserved."""
    row = await env.budget_row(budget_row_id)
    async with env.sessions() as session, session.begin():
        total = (
            await session.execute(
                text(
                    "SELECT COALESCE(SUM(cost_micro_usd), 0) FROM ai_usage_records "
                    "WHERE scope = 'workspace' AND workspace_id = :w AND period_start = :p"
                ),
                {"w": row.workspace_id, "p": row.period_start},
            )
        ).scalar_one()
    return row.reserved_micro_usd == 0 and row.spent_micro_usd == total


# ---- a lapsed lease (spec 8.2, AC-42) -----------------------------------------------------------


async def test_a_lapsed_lease_is_re_enqueued_only_after_it_has_been_dead_for_180_seconds(
    env: AiDbEnv,
) -> None:
    """AC-42: the lease ends at 180 s; the reaper acts once it has been over for another 180 s."""
    clock = env.clock()
    _, request_id, _ = await _claimed(env, clock)
    queue = RecordingQueue()
    reaper = build_reaper(env, clock, queue)

    clock.advance(timedelta(seconds=359))
    assert (await reaper.reap_stale_requests(BUCKET)).requeued_expired == 0
    assert queue.jobs == []

    clock.advance(timedelta(seconds=2))
    summary = await reaper.reap_stale_requests(BUCKET)

    assert summary.requeued_expired == 1
    (job,) = queue.jobs
    assert job.job_type == ai_jobs.EXECUTE_REQUEST_JOB
    assert job.payload == {"request_id": str(request_id)}
    assert (await env.request_row(request_id)).status == "running", "the claim itself is untouched"


async def test_after_five_attempts_a_lapsed_lease_fails_with_execution_abandoned(
    env: AiDbEnv,
) -> None:
    """AC-42: attempt 5 is the last; the request ends ``failed`` and one ``ai.request_failed`` is
    published. Nothing is re-enqueued."""
    clock = env.clock()
    _, request_id, _ = await _claimed(env, clock)
    async with env.sessions() as session, session.begin():
        await session.execute(
            text("UPDATE ai_requests SET attempt_count = 5 WHERE id = :id"), {"id": request_id}
        )
    queue = RecordingQueue()
    clock.advance(timedelta(seconds=361))

    summary = await build_reaper(env, clock, queue).reap_stale_requests(BUCKET)

    assert (summary.failed_expired, summary.requeued_expired) == (1, 0) and queue.jobs == []
    row = await env.request_row(request_id)
    assert (row.status, row.error_code) == ("failed", "execution_abandoned")
    assert row.completed_at == clock.now() and row.lease_owner is None
    (event,) = await _events(env, request_id, "ai.request_failed")
    assert event.payload["error_code"] == "execution_abandoned"


async def test_the_failing_update_cannot_overwrite_a_newer_claim(env: AiDbEnv) -> None:
    """INV-28: the statement matches the epoch and the lease end the reaper read. A newer claim
    (epoch 2) makes it affect 0 rows and the request is untouched."""
    clock = env.clock()
    _, request_id, _ = await _claimed(env, clock)
    first_expiry = (await env.request_row(request_id)).lease_expires_at
    clock.advance(timedelta(seconds=400))
    async with env.sessions() as session, session.begin():
        assert (
            await request_repo.claim_async_request(
                session, request_id, worker_id="w2", now=clock.now(), lease_seconds=180
            )
            == 2
        )

    async with env.sessions() as session, session.begin():
        stale = await request_repo.fail_expired_request(
            session, request_id, epoch=1, lease_expires_at=first_expiry, now=clock.now()
        )
    assert stale is None
    row = await env.request_row(request_id)
    assert (row.status, row.lease_epoch, row.lease_owner) == ("running", 2, "w2")

    async with env.sessions() as session, session.begin():
        current = await request_repo.fail_expired_request(
            session,
            request_id,
            epoch=2,
            lease_expires_at=row.lease_expires_at,
            now=clock.now(),
        )
    assert current is not None
    assert (await env.request_row(request_id)).status == "failed"


# ---- queued backstop (spec 8.2) -----------------------------------------------------------------


async def test_a_queued_request_older_than_five_minutes_is_re_enqueued(env: AiDbEnv) -> None:
    """Spec 8.2: a backstop for a lost job message; 299 s is too early, 301 s is stale."""
    clock = env.clock()
    _, request_id = await _queued(env, clock)
    queue = RecordingQueue()
    reaper = build_reaper(env, clock, queue)

    clock.advance(timedelta(seconds=299))
    assert (await reaper.reap_stale_requests(BUCKET)).requeued_queued == 0

    clock.advance(timedelta(seconds=2))
    assert (await reaper.reap_stale_requests(BUCKET)).requeued_queued == 1

    (job,) = queue.jobs
    assert job.payload == {"request_id": str(request_id)}
    assert (await env.request_row(request_id)).status == "queued"


# ---- stale reserved records (spec 8.2, AC-37, INV-14) -------------------------------------------


async def test_a_stale_async_reservation_is_abandoned_at_its_estimate(env: AiDbEnv) -> None:
    """AC-37, INV-14: reserved for 359 s nothing happens; at 361 s the record becomes ``abandoned``
    with ``cost = reserved`` and the budget row still matches its usage records (spent, not
    reserved)."""
    clock = env.clock()
    workspace_id, request_id, _ = await _claimed(env, clock)
    record_id, budget_row_id = await _reserve(env, clock, workspace_id, request_id)
    reaper = build_reaper(env, clock, RecordingQueue())

    clock.advance(timedelta(seconds=359))
    assert (await reaper.reap_stale_requests(BUCKET)).abandoned_records == 0
    assert (await _usage(env, record_id)).status == "reserved"

    clock.advance(timedelta(seconds=2))
    assert (await reaper.reap_stale_requests(BUCKET)).abandoned_records == 1

    record = await _usage(env, record_id)
    assert record.status == "abandoned" and record.cost_micro_usd == ESTIMATE
    assert record.finished_at == clock.now()
    budget = await env.budget_row(budget_row_id)
    assert (budget.spent_micro_usd, budget.reserved_micro_usd) == (ESTIMATE, 0)
    assert await _budget_matches_usage(env, budget_row_id)


async def test_a_second_run_of_the_same_bucket_changes_nothing(env: AiDbEnv) -> None:
    """Spec 8.2: the bucket is the idempotency key; a record is abandoned at most once."""
    clock = env.clock()
    workspace_id, request_id, _ = await _claimed(env, clock)
    record_id, budget_row_id = await _reserve(env, clock, workspace_id, request_id)
    reaper = build_reaper(env, clock, RecordingQueue())
    clock.advance(timedelta(seconds=361))
    await reaper.reap_stale_requests(BUCKET)
    before = await env.budget_row(budget_row_id)

    again = await reaper.reap_stale_requests(BUCKET)

    assert again.abandoned_records == 0
    after = await env.budget_row(budget_row_id)
    assert (after.spent_micro_usd, after.reserved_micro_usd) == (
        before.spent_micro_usd,
        before.reserved_micro_usd,
    )
    assert (await _usage(env, record_id)).status == "abandoned"


async def test_two_concurrent_runs_abandon_the_record_once(env: AiDbEnv) -> None:
    """Spec 8.2: concurrent runs of one bucket charge the estimate exactly once (INV-14)."""
    clock = env.clock()
    workspace_id, request_id, _ = await _claimed(env, clock)
    _, budget_row_id = await _reserve(env, clock, workspace_id, request_id)
    clock.advance(timedelta(seconds=361))

    first, second = await asyncio.gather(
        build_reaper(env, clock, RecordingQueue()).reap_stale_requests(BUCKET),
        build_reaper(env, clock, RecordingQueue()).reap_stale_requests(BUCKET),
    )

    assert first.abandoned_records + second.abandoned_records == 1
    assert (await env.budget_row(budget_row_id)).spent_micro_usd == ESTIMATE
    assert await _budget_matches_usage(env, budget_row_id)


# ---- sync requests (spec 8.2, AC-45) ------------------------------------------------------------


async def test_a_sync_request_stuck_for_420_seconds_is_failed_and_its_record_abandoned(
    env: AiDbEnv,
) -> None:
    """AC-45: at 419 s nothing changes; at 421 s the record is abandoned at its estimate and the
    request ends ``failed`` with ``execution_abandoned`` and publishes no event."""
    clock = env.clock()
    workspace_id = await env.new_workspace()
    request_id = await env.sync_request(workspace_id, clock)
    env.requests.append(request_id)
    record_id, budget_row_id = await _reserve(env, clock, workspace_id, request_id)
    reaper = build_reaper(env, clock, RecordingQueue())

    clock.advance(timedelta(seconds=419))
    summary = await reaper.reap_stale_requests(BUCKET)
    assert (summary.failed_sync, summary.abandoned_records) == (0, 0)
    assert (await env.request_row(request_id)).status == "running"

    clock.advance(timedelta(seconds=2))
    summary = await reaper.reap_stale_requests(BUCKET)

    assert (summary.failed_sync, summary.abandoned_records) == (1, 1)
    row = await env.request_row(request_id)
    assert (row.status, row.error_code) == ("failed", "execution_abandoned")
    assert (await _usage(env, record_id)).status == "abandoned"
    assert await env.events(request_id) == [], "a sync request publishes no event"
    assert await _budget_matches_usage(env, budget_row_id)


# ---- the registered handler ---------------------------------------------------------------------


async def test_the_registered_reap_handler_passes_the_bucket_to_the_reaper(env: AiDbEnv) -> None:
    """Spec 8.2: payload ``{"bucket": ...}``; the job is the only trigger (no cron CLI here)."""
    seen: list[str] = []

    class StubReaper:
        async def reap_stale_requests(self, bucket: str) -> None:
            seen.append(bucket)

    orchestrator, _ = build_orchestrator(env, env.clock())
    registry = JobRegistry()
    ai_jobs.register_ai_jobs(registry, orchestrator, worker_id="w-reap", reaper=StubReaper())

    handler = registry.get("ai_platform.reap_stale_requests", 1)
    await handler(
        JobEnvelope(job_type="ai_platform.reap_stale_requests", payload={"bucket": BUCKET})
    )

    assert seen == [BUCKET]
