"""Job names, the ``ai.request_queued`` consumer and the job registration (spec 7, 8; T-029).

How the async path is wired, end to end:

1. ``AiOrchestrator.submit`` stores the request and the ``ai.request_queued`` outbox event in one
   transaction.
2. The event worker delivers that event to ``request_queued_handler`` (through ``handle_once``,
   so a second delivery of the same event does nothing). The handler enqueues one
   ``ai_platform.execute_request`` job.
3. The job worker calls the handler registered by ``register_ai_jobs``, which runs
   ``AiOrchestrator.execute_request``.

Payloads and metadata carry identifiers only (spec 8, INV-18 to INV-20): a request id, a bucket,
and the ``request_id`` and ``traceparent`` correlation values of the originating event. Never a
prompt, a completion, a key or any other content.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.events_outbox import EventEnvelope
from app.jobs_workers import JobEnvelope, JobRegistry

# The names are fixed by the spec (7 and 8). Tests pin them so a typo cannot orphan the pipeline.
EXECUTE_REQUEST_JOB = "ai_platform.execute_request"
REAP_STALE_REQUESTS_JOB = "ai_platform.reap_stale_requests"
REQUEST_QUEUED_CONSUMER = "ai_platform.request_queued"
# The one event type this module consumes (spec 7). The consumer name above is also the name the
# deployment must give the event worker's group: ``EventWorker`` passes its group to ``handle_once``
# as the deduplication name, so ``EventWorker(..., group=REQUEST_QUEUED_CONSUMER)`` is what makes
# the deduplication row carry the name the spec fixes.
REQUEST_QUEUED_EVENT = "ai.request_queued"

# The only event metadata copied onto a job, so logs of the worker continue the original request.
_CORRELATION_KEYS = ("request_id", "traceparent")

# The shape ``handle_once`` and ``EventWorker`` expect from a handler.
EventHandler = Callable[[AsyncSession, EventEnvelope], Awaitable[None]]


# The three protocols below are the narrow shapes this module needs. Using them instead of the
# concrete JobQueue, AiOrchestrator and AiReaper keeps this module free of import cycles and lets
# tests pass a recording queue or a stub without Redis.


class JobEnqueuer(Protocol):
    """Anything that can enqueue a job (the real ``JobQueue`` in production)."""

    async def enqueue(self, job: JobEnvelope) -> object: ...


class RequestExecutor(Protocol):
    """The orchestrator's worker entry point."""

    async def execute_request(self, request_id: UUID, *, worker_id: str) -> None: ...


class StaleRequestReaper(Protocol):
    """The reaper's job entry point."""

    async def reap_stale_requests(self, bucket: str) -> object: ...


def execute_job(request_id: UUID, metadata: dict[str, str] | None = None) -> JobEnvelope:
    """The ``execute_request`` job for one request: identifiers only.

    Shared by the consumer and the reaper so both enqueue exactly the same job shape.
    """
    return JobEnvelope(
        job_type=EXECUTE_REQUEST_JOB,
        job_version=1,
        payload={"request_id": str(request_id)},
        metadata=metadata or {},
    )


def request_queued_handler(
    queue: JobEnqueuer,
) -> Callable[[AsyncSession, EventEnvelope], Awaitable[None]]:
    """The ``handle_once`` handler of ``ai.request_queued``: enqueue one ``execute_request`` job.

    The request id comes from the event's aggregate id, not from a client-supplied value. If the
    enqueue fails, the exception rolls back the ``handle_once`` marker, so the outbox relay
    redelivers the event and the enqueue is tried again (spec 7, "makes enqueue failure
    recoverable"). A job that is enqueued twice by such a retry is harmless: the second claim
    matches 0 rows and returns without effect (spec 8.1).
    """

    async def handle(session: AsyncSession, event: EventEnvelope) -> None:
        # ``session`` belongs to ``handle_once``; this handler only enqueues, so it does not use it.
        if event.event_type != REQUEST_QUEUED_EVENT:
            # Not ours (spec 7: this module consumes only its own ``ai.request_queued``). An
            # event of another type reaching this group is ignored, never turned into a job. The
            # delivery is still acknowledged, because nothing here can make it succeed later.
            return
        metadata = {key: event.metadata[key] for key in _CORRELATION_KEYS if key in event.metadata}
        await queue.enqueue(execute_job(event.aggregate_id, metadata))

    return handle


def register_event_handlers(queue: JobEnqueuer) -> Mapping[str, EventHandler]:
    """The event handlers of this module, keyed by event type (spec 5.6, decision D-H).

    Today only ``ai.request_queued``. The caller runs an ``EventWorker`` built with
    ``group=REQUEST_QUEUED_CONSUMER`` and passes it ``handlers[REQUEST_QUEUED_EVENT]``, so the
    deduplication row is named as the spec requires. The spec's signature takes the platform
    object; it does not exist yet (``build_ai_platform`` is a later task), so the job queue is
    passed directly for now.
    """
    return {REQUEST_QUEUED_EVENT: request_queued_handler(queue)}


def register_ai_jobs(
    registry: JobRegistry,
    executor: RequestExecutor,
    *,
    worker_id: str,
    reaper: StaleRequestReaper | None = None,
) -> None:
    """Register ``execute_request`` v1 and, when a reaper is given, ``reap_stale_requests`` v1.

    ``worker_id`` names this worker process in the request's lease (``lease_owner``). It must be
    unique per process; the lease epoch, not the name, is what fences a stale worker (INV-28).
    """

    async def execute(job: JobEnvelope) -> None:
        raw = job.payload.get("request_id")
        try:
            request_id = UUID(raw) if isinstance(raw, str) else None
        except ValueError:
            request_id = None
        if request_id is None:
            # A poison job: retrying cannot fix it, so the queue dead-letters it after its attempts.
            # The text is fixed and never echoes the payload.
            raise ValueError("The execute_request payload needs a valid request_id")
        # No try/except here on purpose (spec 8.1, retry policy). A provider or schema failure ends
        # the request inside ``execute_request`` and returns normally, so the queue never retries
        # it and a provider call is never paid for twice. Only infrastructure errors (database,
        # Redis, a crash) reach this point, and those must raise so the queue applies its retry.
        await executor.execute_request(request_id, worker_id=worker_id)

    registry.register(EXECUTE_REQUEST_JOB, 1, execute)

    if reaper is not None:
        stale_reaper = reaper  # a local name, so the closure below keeps the narrowed type

        async def reap_stale(job: JobEnvelope) -> None:
            bucket = job.payload.get("bucket")
            if not isinstance(bucket, str) or not bucket:
                raise ValueError("The reap_stale_requests payload needs a bucket")
            await stale_reaper.reap_stale_requests(bucket)

        registry.register(REAP_STALE_REQUESTS_JOB, 1, reap_stale)
