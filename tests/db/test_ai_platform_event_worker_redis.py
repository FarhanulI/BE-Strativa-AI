"""T-029 follow-up F1: the ``ai.request_queued`` consumer through the real ``EventWorker``.

Covers AC-39 end to end with real parts: ``submit`` writes the outbox row, the real ``OutboxRelay``
puts it on a real Redis stream, the real ``EventWorker`` (group ``ai_platform.request_queued``)
delivers it to the handler from ``register_event_handlers``, and the real ``JobQueue`` receives one
``ai_platform.execute_request`` job. A second delivery of the same event enqueues nothing and the
deduplication row carries the consumer name the spec fixes (spec 7: ``ai_platform.request_queued``).

Marked ``db`` and ``redis``: skipped without ``TEST_REDIS_URL`` (visible reason), failed when Redis
is configured but unreachable. Local Postgres and local Redis only. Synthetic data only.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

import app.ai_platform as ai_platform
from app.ai_platform import AiCallContext, AiTaskName, AiTaskRequest
from app.ai_platform.jobs import EXECUTE_REQUEST_JOB, REQUEST_QUEUED_CONSUMER
from app.core import Settings
from app.jobs_workers import EventWorker, JobQueue, OutboxRelay
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import build_orchestrator

pytestmark = [pytest.mark.db, pytest.mark.redis]

EVENT_TYPE = "ai.request_queued"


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


async def _submit_and_relay(env: AiDbEnv, redis_client, stream: str) -> tuple[UUID, UUID]:
    """Submit one async request and relay its outbox row to ``stream``; return (request, event)."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    ctx = AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-f1")
    request = AiTaskRequest(
        task=AiTaskName.GENERATE_HOOK_VARIATIONS,
        instructions="synthetic instructions",
        instructions_version="hooks.v3",
    )
    request_id = (await orchestrator.submit(ctx, request, idempotency_key=uuid4())).request_id
    async with env.sessions() as session, session.begin():
        event_id = (
            await session.execute(
                text(
                    "SELECT event_id FROM outbox_events "
                    "WHERE aggregate_id = :id AND event_type = :t"
                ),
                {"id": request_id, "t": EVENT_TYPE},
            )
        ).scalar_one()
    # The event's ``available_at`` comes from the environment's private calendar (a fake clock far
    # in the future), so the relay must read the same calendar or it claims nothing.
    relay = OutboxRelay(
        env.sessions, redis_client, stream=stream, relay_id="relay-f1", clock=env.clock()
    )
    assert await relay.run_once(limit=1, event_ids=[event_id]) == 1
    return request_id, event_id


async def _remove(env: AiDbEnv, event_id: UUID) -> None:
    async with env.sessions() as session, session.begin():
        await session.execute(
            text("DELETE FROM processed_events WHERE event_id = :e"), {"e": event_id}
        )
        await session.execute(
            text("DELETE FROM outbox_events WHERE event_id = :e"), {"e": event_id}
        )


async def test_the_real_event_worker_enqueues_one_job_and_ignores_a_redelivery(
    redis_scope, env: AiDbEnv
) -> None:
    """AC-39: one job on the real queue; the same event delivered twice enqueues nothing more; the
    deduplication row is named ``ai_platform.request_queued`` (the worker group)."""
    redis = redis_scope.client
    events_stream = redis_scope.name("events")
    jobs_stream = redis_scope.name("jobs")
    request_id, event_id = await _submit_and_relay(env, redis, events_stream)
    try:
        queue = JobQueue(redis, stream=jobs_stream, dead_letter_stream=redis_scope.name("dead"))
        handler = ai_platform.register_event_handlers(queue)[EVENT_TYPE]
        worker = EventWorker(
            env.sessions,
            redis,
            consumer_name="worker-f1",
            stream=events_stream,
            group=REQUEST_QUEUED_CONSUMER,
        )

        assert await worker.run_once(handler) == 1
        entries = await redis.xrange(jobs_stream)
        assert len(entries) == 1
        fields = {key.decode(): value.decode() for key, value in entries[0][1].items()}
        assert fields["job_type"] == EXECUTE_REQUEST_JOB
        assert json.loads(fields["payload"]) == {"request_id": str(request_id)}

        # The same event delivered again (a redelivery from the stream): acknowledged, no new job.
        original = (await redis.xrange(events_stream))[0][1]
        await redis.xadd(events_stream, original)
        assert await worker.run_once(handler) == 1
        assert await redis.xlen(jobs_stream) == 1

        async with env.sessions() as session, session.begin():
            names = (
                (
                    await session.execute(
                        text("SELECT consumer_name FROM processed_events WHERE event_id = :e"),
                        {"e": event_id},
                    )
                )
                .scalars()
                .all()
            )
        assert names == [REQUEST_QUEUED_CONSUMER]
    finally:
        await _remove(env, event_id)
