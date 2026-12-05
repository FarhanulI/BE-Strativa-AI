"""T-029 checkpoint 3: the queue consumer and the job handlers (database).

Covers AC-39 (the consumer of ``ai.request_queued`` enqueues exactly one ``execute_request`` job
even when the event is delivered twice), AC-41 (the registered handler runs the request once and a
second delivery of the job is a no-op), AC-44 (a missing credential ends the request and the handler
returns normally, so the queue does not retry), INV-16, and INV-18 to INV-20 (a full async run
with a sentinel leaves no content in logs, events or job payloads and no ``token``-named key).

Written before the code. Interface pinned here (decision D-G, to confirm with the owner):

* new module ``app/ai_platform/jobs.py`` with
  ``EXECUTE_REQUEST_JOB = "ai_platform.execute_request"`` and
  ``REQUEST_QUEUED_CONSUMER = "ai_platform.request_queued"``;
* ``jobs.request_queued_handler(queue)`` returns an event handler ``(session, event) -> None`` for
  ``handle_once``. It enqueues one job through ``queue.enqueue(JobEnvelope)`` (anything with that
  coroutine, so these tests need no Redis). The payload is ``{"request_id": "<uuid>"}`` only, the
  metadata carries the event's ``request_id`` and ``traceparent`` when present;
* ``jobs.register_ai_jobs(registry, orchestrator, *, worker_id)`` registers
  ``ai_platform.execute_request`` v1. The handler calls ``orchestrator.execute_request`` with the
  payload's ``request_id`` and lets infrastructure errors propagate.

Synthetic text only.
"""

from __future__ import annotations

import importlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.ai_platform import AiCallContext, AiTaskName, AiTaskRequest, ScriptedResponse
from app.core import FakeClock, Settings
from app.events_outbox import EventEnvelope, handle_once
from app.jobs_workers import JobEnvelope, JobRegistry
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import VALID_OUTPUT_JSON, build_orchestrator

pytestmark = pytest.mark.db


class _LazyJobs:
    """``app.ai_platform.jobs`` resolved on first use, so the red run (before the module exists)
    fails test by test instead of stopping pytest at collection."""

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("app.ai_platform.jobs"), name)


ai_jobs = _LazyJobs()

TASK = AiTaskName.GENERATE_HOOK_VARIATIONS
LABEL = "hooks.v3"
SENTINEL = "SENTINEL-JOBS-5e7a"


class RecordingQueue:
    """Stands in for ``JobQueue``: keeps every enqueued job."""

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


def _request(instructions: str = "synthetic instructions") -> AiTaskRequest:
    return AiTaskRequest(task=TASK, instructions=instructions, instructions_version=LABEL)


def _ok(raw: str = VALID_OUTPUT_JSON) -> ScriptedResponse:
    return ScriptedResponse.ok(raw, input_units=1000, output_units=200)


async def _submit(
    env: AiDbEnv, orchestrator: Any, workspace_id: UUID, text_: str | None = None
) -> UUID:
    ctx = AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-jobs")
    request = _request() if text_ is None else _request(text_)
    return (await orchestrator.submit(ctx, request, idempotency_key=uuid4())).request_id


async def _queued_envelope(env: AiDbEnv, request_id: UUID) -> EventEnvelope:
    """The stored ``ai.request_queued`` event, rebuilt as the relay and event worker deliver it."""
    async with env.sessions() as session, session.begin():
        row = (
            await session.execute(
                text(
                    "SELECT event_id, event_type, event_version, aggregate_type, aggregate_id, "
                    "workspace_id, occurred_at, payload, metadata FROM outbox_events "
                    "WHERE aggregate_id = :id AND event_type = 'ai.request_queued'"
                ),
                {"id": request_id},
            )
        ).one()
    return EventEnvelope(
        event_id=row.event_id,
        event_type=row.event_type,
        event_version=row.event_version,
        aggregate_type=row.aggregate_type,
        aggregate_id=str(row.aggregate_id),
        workspace_id=row.workspace_id,
        occurred_at=row.occurred_at,
        payload=row.payload,
        metadata=row.metadata,
    )


async def _deliver(env: AiDbEnv, event: EventEnvelope, queue: RecordingQueue) -> bool:
    async with env.sessions() as session, session.begin():
        return await handle_once(
            session,
            consumer_name=ai_jobs.REQUEST_QUEUED_CONSUMER,
            event=event,
            handler=ai_jobs.request_queued_handler(queue),
        )


async def _row(env: AiDbEnv, request_id: UUID) -> Any:
    return await env.request_row(request_id)


# ---- the consumer (AC-39) -----------------------------------------------------------------------


async def test_the_consumer_name_and_job_type_are_the_specified_ones() -> None:
    """AC-39: spec 7 and 8.1 fix both names, so a typo cannot silently orphan the pipeline."""
    assert ai_jobs.REQUEST_QUEUED_CONSUMER == "ai_platform.request_queued"
    assert ai_jobs.EXECUTE_REQUEST_JOB == "ai_platform.execute_request"


async def test_a_queued_event_enqueues_exactly_one_job_even_when_delivered_twice(
    env: AiDbEnv,
) -> None:
    """AC-39: ``handle_once`` makes the second delivery a no-op, so one job, identifiers only."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    request_id = await _submit(env, orchestrator, workspace_id)
    event = await _queued_envelope(env, request_id)
    queue = RecordingQueue()

    assert await _deliver(env, event, queue) is True
    assert await _deliver(env, event, queue) is False

    (job,) = queue.jobs
    assert job.job_type == ai_jobs.EXECUTE_REQUEST_JOB and job.job_version == 1
    assert job.payload == {"request_id": str(request_id)}, "identifiers only (spec 8)"


async def test_the_job_metadata_continues_the_originating_request(env: AiDbEnv) -> None:
    """AC-39: spec 8: metadata carries ``request_id`` and ``traceparent`` for log correlation."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    request_id = await _submit(env, orchestrator, workspace_id)
    event = await _queued_envelope(env, request_id)
    event = event.model_copy(
        update={"metadata": {"request_id": "req-origin", "traceparent": "tp-1"}}
    )
    queue = RecordingQueue()

    await _deliver(env, event, queue)

    (job,) = queue.jobs
    assert job.metadata == {"request_id": "req-origin", "traceparent": "tp-1"}


async def test_an_event_of_another_type_enqueues_nothing(env: AiDbEnv) -> None:
    """AC-39: the consumer reacts only to ``ai.request_queued`` (spec 7); a different event type
    delivered to the same group is ignored, never turned into a job."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    request_id = await _submit(env, orchestrator, workspace_id)
    event = (await _queued_envelope(env, request_id)).model_copy(
        update={"event_type": "ai.request_completed"}
    )
    queue = RecordingQueue()

    await _deliver(env, event, queue)

    assert queue.jobs == []


async def test_register_event_handlers_maps_the_queued_event_to_its_handler(env: AiDbEnv) -> None:
    """AC-39 (decision D-H): ``register_event_handlers`` returns a mapping keyed by event type with
    exactly one entry, and that handler enqueues one job."""
    import app.ai_platform as ai_platform

    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    request_id = await _submit(env, orchestrator, workspace_id)
    event = await _queued_envelope(env, request_id)
    queue = RecordingQueue()

    handlers = ai_platform.register_event_handlers(queue)

    assert set(handlers) == {"ai.request_queued"}
    async with env.sessions() as session, session.begin():
        await handlers["ai.request_queued"](session, event)
    (job,) = queue.jobs
    assert job.payload == {"request_id": str(request_id)}


# ---- the handler (AC-41, AC-44) -----------------------------------------------------------------


def _registry(orchestrator: Any) -> JobRegistry:
    registry = JobRegistry()
    ai_jobs.register_ai_jobs(registry, orchestrator, worker_id="w-jobs")
    return registry


def _job(request_id: UUID) -> JobEnvelope:
    return JobEnvelope(
        job_type=ai_jobs.EXECUTE_REQUEST_JOB, payload={"request_id": str(request_id)}
    )


async def test_the_registered_handler_runs_the_request_once(env: AiDbEnv) -> None:
    """AC-41, INV-16: the job reaches ``succeeded``; the same job delivered again does nothing."""
    workspace_id = await env.new_workspace()
    orchestrator, provider = build_orchestrator(env, env.clock(), script=[_ok(), _ok()])
    request_id = await _submit(env, orchestrator, workspace_id)
    handler = _registry(orchestrator).get(ai_jobs.EXECUTE_REQUEST_JOB, 1)

    await handler(_job(request_id))
    await handler(_job(request_id))

    assert (await _row(env, request_id)).status == "succeeded"
    assert len(provider.calls) == 1


async def test_a_missing_credential_returns_normally_so_the_queue_never_retries(
    env: AiDbEnv,
) -> None:
    """AC-44: the handler must not raise for ``provider_not_configured``; a raise would consume a
    queue attempt and end on ``jobs:dead`` (spec 8.1)."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock(), key=None)
    request_id = await _submit(env, orchestrator, workspace_id)
    handler = _registry(orchestrator).get(ai_jobs.EXECUTE_REQUEST_JOB, 1)

    await handler(_job(request_id))  # an exception here fails the test

    row = await _row(env, request_id)
    assert row.status == "failed" and row.error_code == "provider_not_configured"


async def test_an_infrastructure_error_propagates_so_the_queue_applies_its_retry_policy(
    env: AiDbEnv,
) -> None:
    """AC-41: spec 8.1 retry policy, layer two. A database or Redis failure must raise."""

    class Broken:
        async def execute_request(self, request_id: UUID, *, worker_id: str) -> None:
            raise ConnectionError("synthetic infrastructure failure")

    handler = _registry(Broken()).get(ai_jobs.EXECUTE_REQUEST_JOB, 1)

    with pytest.raises(ConnectionError):
        await handler(_job(uuid4()))


async def test_a_payload_without_a_valid_request_id_is_rejected(env: AiDbEnv) -> None:
    """AC-41: the payload carries only ``request_id``; a malformed one is a poison job, which the
    queue dead-letters after its attempts, so the handler raises rather than guessing."""
    orchestrator, _ = build_orchestrator(env, env.clock())
    handler = _registry(orchestrator).get(ai_jobs.EXECUTE_REQUEST_JOB, 1)

    with pytest.raises(ValueError):
        await handler(
            JobEnvelope(job_type=ai_jobs.EXECUTE_REQUEST_JOB, payload={"request_id": "x"})
        )


# ---- privacy over the whole async path (INV-18 to INV-20) ---------------------------------------


@pytest.mark.parametrize(
    "case", ["success", "schema_failure", "budget_refusal", "missing_credentials"]
)
async def test_no_content_reaches_logs_events_or_job_payloads(
    env: AiDbEnv, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    """INV-18 to INV-20: submit, consume, execute four outcomes with a sentinel in the prompt and
    in the completion. Logs, events and job payloads and metadata never hold it, and no key is
    named ``token``."""
    workspace_id = await env.new_workspace()
    clock: FakeClock = env.clock()
    completion = json.dumps({"value": SENTINEL})
    if case == "success":
        kwargs: dict[str, Any] = {"script": [_ok(completion)]}
    elif case == "schema_failure":
        bad = _ok(f"not json {SENTINEL}")
        kwargs = {"script": [bad, bad, bad]}
    elif case == "budget_refusal":
        kwargs = {"budget_usd": "0.0001", "script": [_ok(completion)]}
    else:
        kwargs = {"key": None}
    funded, _ = build_orchestrator(env, clock)
    runner, _ = build_orchestrator(env, clock, **kwargs)
    queue = RecordingQueue()
    with capture_logs() as records, caplog.at_level(logging.DEBUG):
        request_id = await _submit(env, funded, workspace_id, SENTINEL)
        await _deliver(env, await _queued_envelope(env, request_id), queue)
        handler = _registry(runner).get(ai_jobs.EXECUTE_REQUEST_JOB, 1)
        await handler(queue.jobs[0])

    seen = json.dumps(records, default=str) + caplog.text
    for job in queue.jobs:
        seen += job.model_dump_json()
    events = await env.events(request_id)
    for event in events:
        seen += json.dumps(event.payload, default=str)
    assert SENTINEL not in seen
    assert not any("token" in key for event in events for key in event.payload)
    assert not any("token" in key for job in queue.jobs for key in (*job.payload, *job.metadata))
