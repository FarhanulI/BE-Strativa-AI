"""Request repository: SQL for the sync request row of ``ai_requests`` (spec 4.1, 4.5).

INTERNAL to ai_platform (not exported from the package root). Statements only: no events, no audit
records, no orchestration. The caller owns the transaction.

Rules that hold for every function here:

* The session is passed in. Nothing here commits, rolls back or flushes a transaction boundary.
* Counts and money are plain ``int``. ``bool``, non-int and negative values raise ``ValueError``.
* Time is a parameter (INV-22). Nothing here reads a clock.
* Every statement uses bound parameters.
* Nothing here takes or logs prompts, completions or user content. The only payload accepted is the
  already-validated output of a succeeded request, which is stored and never logged.
* Validation raises ``ValueError`` with fixed text, before any statement runs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_platform.enums import AiTaskName
from app.ai_platform.errors import AiErrorCode
from app.ai_platform.requests import validate_instructions_version
from app.core import new_uuid7

CompletionStatus = Literal["succeeded", "failed"]

_SCOPES = ("workspace", "system")
_ACTORS = ("user", "system", "worker")
_COMPLETION_STATUSES = ("succeeded", "failed")
_TASKS = frozenset(task.value for task in AiTaskName)
_ERROR_CODES = frozenset(code.value for code in AiErrorCode)
_BIGINT_MAX = 2**63 - 1
_INT_MAX = 2**31 - 1


# --------------------------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------------------------


def _aware(name: str, value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value


def _uuid(name: str, value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError(f"{name} must be a UUID")
    return value


def _check_scope(scope: object, workspace_id: object) -> None:
    """Same rule as the check constraint ``(scope = 'workspace') = (workspace_id IS NOT NULL)``."""
    if scope not in _SCOPES:
        raise ValueError("scope must be 'workspace' or 'system'")
    if scope == "workspace":
        _uuid("workspace_id", workspace_id)
    elif workspace_id is not None:
        raise ValueError("a system-scope request must not have a workspace_id")


def _check_schema(task: str, name: object, version: object) -> None:
    """Schema name and version are NULL only for ``EMBED_TEXT`` (``ck_ai_requests_schema_name``)."""
    if task == AiTaskName.EMBED_TEXT.value:
        if name is not None or version is not None:
            raise ValueError("EMBED_TEXT has no output schema")
        return
    if not isinstance(name, str) or not name:
        raise ValueError("output_schema_name must be a non-empty string")
    if type(version) is not int or version < 1 or version > _INT_MAX:
        raise ValueError("output_schema_version must be a positive int")


def _output_json(output_payload: object) -> str:
    if not isinstance(output_payload, dict):
        raise ValueError("output_payload must be a dict")
    try:
        return json.dumps(output_payload, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("output_payload must be JSON-serialisable") from None


# --------------------------------------------------------------------------------------------
# Snapshot
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RequestSnapshot:
    """Immutable read of the metadata of one ``ai_requests`` row. Never carries content."""

    id: UUID
    status: str
    error_code: str | None
    scope: str
    workspace_id: UUID | None
    mode: str
    task: str
    input_units: int
    output_units: int
    cost_micro_usd: int
    completed_at: datetime | None
    content_purged_at: datetime | None


# --------------------------------------------------------------------------------------------
# Statements
# --------------------------------------------------------------------------------------------

_INSERT_SYNC = """
INSERT INTO ai_requests
    (id, scope, workspace_id, requested_by_user_id, actor_type, task, output_schema_name,
     output_schema_version, instructions_version, mode, status, lease_epoch,
     correlation_request_id, started_at, created_at, updated_at)
VALUES
    (:id, :scope, :workspace_id, :requested_by_user_id, :actor_type, :task, :schema_name,
     :schema_version, :instructions_version, 'sync', 'running', 0, :correlation, :now, :now, :now)
"""

# One conditional UPDATE: the status guard makes completion happen at most once. The totals are
# scalar subqueries so a request without any ledger row still completes with zeros. Only settled
# rows count (a ``reserved`` row has no figures yet).
_SUM_OF = (
    "(SELECT CAST(COALESCE(SUM(COALESCE(u.{column}, 0)), 0) AS bigint) FROM ai_usage_records u "
    "WHERE u.request_id = r.id AND u.status IN ('succeeded', 'failed', 'abandoned'))"
)

_COMPLETE = f"""
UPDATE ai_requests r
SET status = :status,
    error_code = :error_code,
    completed_at = :now,
    routing_version = COALESCE(:routing_version, r.routing_version),
    output_payload = COALESCE(CAST(:output_payload AS jsonb), r.output_payload),
    input_units = {_SUM_OF.format(column="input_units")},
    output_units = {_SUM_OF.format(column="output_units")},
    cost_micro_usd = {_SUM_OF.format(column="cost_micro_usd")},
    updated_at = :now
WHERE r.id = :id AND r.status = 'running'
RETURNING r.id
"""

_SELECT_SNAPSHOT = """
SELECT id, status, error_code, scope, workspace_id, mode, task, input_units, output_units,
       cost_micro_usd, completed_at, content_purged_at
FROM ai_requests WHERE id = :id
"""


async def insert_sync_request(
    session: AsyncSession,
    *,
    scope: str,
    workspace_id: UUID | None,
    requested_by_user_id: UUID | None,
    actor_type: str,
    task: str,
    output_schema_name: str | None,
    output_schema_version: int | None,
    correlation_request_id: str,
    now: datetime,
    instructions_version: str | None = None,
) -> UUID:
    """Insert a ``sync`` request row, ``running``, and return its id (spec 4.5).

    ``started_at = now``; ``queued_at``, the idempotency key, the fingerprint, the input payload and
    the lease fields stay NULL and ``lease_epoch`` is 0. Nothing is committed: the caller commits.
    """
    _check_scope(scope, workspace_id)
    if requested_by_user_id is not None:
        _uuid("requested_by_user_id", requested_by_user_id)
    if actor_type not in _ACTORS:
        raise ValueError("actor_type must be 'user', 'system' or 'worker'")
    if task not in _TASKS:
        raise ValueError("task is not a registered task")
    _check_schema(task, output_schema_name, output_schema_version)
    validate_instructions_version(instructions_version)
    if instructions_version is not None and task == AiTaskName.EMBED_TEXT.value:
        raise ValueError("EMBED_TEXT has no instructions_version")
    if not isinstance(correlation_request_id, str) or not correlation_request_id:
        raise ValueError("correlation_request_id must be a non-empty string")
    _aware("now", now)

    request_id = new_uuid7(now)
    await session.execute(
        text(_INSERT_SYNC),
        {
            "id": request_id,
            "scope": scope,
            "workspace_id": workspace_id,
            "requested_by_user_id": requested_by_user_id,
            "actor_type": actor_type,
            "task": task,
            "schema_name": output_schema_name,
            "schema_version": output_schema_version,
            "instructions_version": instructions_version,
            "correlation": correlation_request_id,
            "now": now,
        },
    )
    return request_id


async def complete_request(
    session: AsyncSession,
    request_id: UUID,
    *,
    status: str,
    error_code: str | None,
    output_payload: dict[str, Any] | None = None,
    routing_version: str | None = None,
    now: datetime,
) -> bool:
    """Complete a ``running`` request in ONE conditional UPDATE; True only if this call did it.

    Sets the status, ``error_code``, ``completed_at``, the optional ``routing_version`` and
    ``output_payload``, and the three totals as the sum over the request's settled usage rows
    (``succeeded``, ``failed`` or ``abandoned``; NULL units count as 0). A ``failed`` request needs
    a valid ``AiErrorCode`` value, a ``succeeded`` one must have no ``error_code`` and is the only
    one that may carry an ``output_payload``. A second call, or a call on a row that is not
    ``running``, changes nothing and returns False.
    """
    _uuid("request_id", request_id)
    if status not in _COMPLETION_STATUSES:
        raise ValueError("status must be 'succeeded' or 'failed'")
    if status == "succeeded":
        if error_code is not None:
            raise ValueError("a succeeded request must not have an error_code")
    elif not isinstance(error_code, str) or error_code not in _ERROR_CODES:
        raise ValueError("a failed request needs a valid error_code")
    payload_json: str | None = None
    if output_payload is not None:
        if status != "succeeded":
            raise ValueError("only a succeeded request may carry an output_payload")
        payload_json = _output_json(output_payload)
    if routing_version is not None and (
        not isinstance(routing_version, str) or not routing_version
    ):
        raise ValueError("routing_version must be a non-empty string or None")
    _aware("now", now)

    result = await session.execute(
        text(_COMPLETE),
        {
            "id": request_id,
            "status": status,
            "error_code": error_code,
            "now": now,
            "routing_version": routing_version,
            "output_payload": payload_json,
        },
    )
    return result.first() is not None


async def get_request_snapshot(session: AsyncSession, request_id: UUID) -> RequestSnapshot | None:
    """Read the metadata of one request as an immutable snapshot, or None when it is absent."""
    _uuid("request_id", request_id)
    row = (await session.execute(text(_SELECT_SNAPSHOT), {"id": request_id})).first()
    if row is None:
        return None
    return RequestSnapshot(
        id=row.id,
        status=row.status,
        error_code=row.error_code,
        scope=row.scope,
        workspace_id=row.workspace_id,
        mode=row.mode,
        task=row.task,
        input_units=row.input_units,
        output_units=row.output_units,
        cost_micro_usd=row.cost_micro_usd,
        completed_at=row.completed_at,
        content_purged_at=row.content_purged_at,
    )


# --------------------------------------------------------------------------------------------
# Async request (T-029, spec 4.1, 5.2)
# --------------------------------------------------------------------------------------------

_INSERT_ASYNC = """
INSERT INTO ai_requests
    (id, scope, workspace_id, requested_by_user_id, actor_type, task, output_schema_name,
     output_schema_version, instructions_version, mode, status, idempotency_key,
     request_fingerprint, input_payload, lease_epoch, correlation_request_id, queued_at,
     created_at, updated_at)
VALUES
    (:id, :scope, :workspace_id, :requested_by_user_id, :actor_type, :task, :schema_name,
     :schema_version, :instructions_version, 'async', 'queued', :idempotency_key,
     :fingerprint, CAST(:input_payload AS jsonb), 0, :correlation, :now, :now, :now)
"""

_SELECT_BY_KEY = """
SELECT r.id, r.task, r.status, r.error_code, r.request_fingerprint,
       r.input_units, r.output_units, r.cost_micro_usd,
       (SELECT count(*) FROM ai_usage_records u WHERE u.request_id = r.id) AS call_count
FROM ai_requests r
WHERE r.workspace_id = :workspace_id AND r.idempotency_key = :idempotency_key
"""


@dataclass(frozen=True, slots=True)
class AsyncRequestView:
    """What ``submit`` returns for a stored async request: metadata only, never content."""

    id: UUID
    task: str
    status: str
    error_code: str | None
    fingerprint: str
    input_units: int
    output_units: int
    cost_micro_usd: int
    call_count: int


async def find_async_request(
    session: AsyncSession, workspace_id: UUID, idempotency_key: UUID
) -> AsyncRequestView | None:
    """The workspace's async request stored under ``idempotency_key``, or None."""
    _uuid("workspace_id", workspace_id)
    _uuid("idempotency_key", idempotency_key)
    row = (
        await session.execute(
            text(_SELECT_BY_KEY),
            {"workspace_id": workspace_id, "idempotency_key": idempotency_key},
        )
    ).first()
    if row is None:
        return None
    return AsyncRequestView(
        id=row.id,
        task=row.task,
        status=row.status,
        error_code=row.error_code,
        fingerprint=row.request_fingerprint,
        input_units=row.input_units,
        output_units=row.output_units,
        cost_micro_usd=row.cost_micro_usd,
        call_count=int(row.call_count),
    )


# The two single-request reads behind ``get_status`` and ``get_output`` (spec 5.2). They look the
# request up by id only and return its ``workspace_id``; the CALLER compares it with the context's
# workspace and answers ``NotFound`` on a mismatch, so no workspace value from a client is trusted
# here. The status read never selects the content columns.
_SELECT_STATUS = """
SELECT r.id, r.workspace_id, r.task, r.status, r.error_code,
       r.input_units, r.output_units, r.cost_micro_usd,
       (SELECT count(*) FROM ai_usage_records u WHERE u.request_id = r.id) AS call_count
FROM ai_requests r
WHERE r.id = :request_id
"""

_SELECT_OUTPUT = """
SELECT r.workspace_id, r.status, r.output_schema_name, r.output_schema_version,
       r.output_payload
FROM ai_requests r
WHERE r.id = :request_id
"""


@dataclass(frozen=True, slots=True)
class RequestStatusView:
    """Metadata of one request for ``get_status``, with its owning workspace. Never content."""

    id: UUID
    workspace_id: UUID | None
    task: str
    status: str
    error_code: str | None
    input_units: int
    output_units: int
    cost_micro_usd: int
    call_count: int


@dataclass(frozen=True, slots=True)
class RequestOutputView:
    """What ``get_output`` needs: the owner, the status and the stored output (``None`` when it
    was purged or never stored, as for a sync request)."""

    workspace_id: UUID | None
    status: str
    output_schema_name: str
    output_schema_version: int
    output_payload: Any | None


async def find_request_status(session: AsyncSession, request_id: UUID) -> RequestStatusView | None:
    """The request with this id (any workspace), or None. The caller applies the workspace rule."""
    _uuid("request_id", request_id)
    row = (await session.execute(text(_SELECT_STATUS), {"request_id": request_id})).first()
    if row is None:
        return None
    return RequestStatusView(
        id=row.id,
        workspace_id=row.workspace_id,
        task=row.task,
        status=row.status,
        error_code=row.error_code,
        input_units=row.input_units,
        output_units=row.output_units,
        cost_micro_usd=row.cost_micro_usd,
        call_count=int(row.call_count),
    )


async def find_request_output(session: AsyncSession, request_id: UUID) -> RequestOutputView | None:
    """The stored output with its owner, or None. The caller applies the workspace rule."""
    _uuid("request_id", request_id)
    row = (await session.execute(text(_SELECT_OUTPUT), {"request_id": request_id})).first()
    if row is None:
        return None
    return RequestOutputView(
        workspace_id=row.workspace_id,
        status=row.status,
        output_schema_name=row.output_schema_name,
        output_schema_version=row.output_schema_version,
        output_payload=row.output_payload,
    )


async def insert_async_request(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    requested_by_user_id: UUID | None,
    actor_type: str,
    task: str,
    output_schema_name: str,
    output_schema_version: int,
    instructions_version: str | None,
    idempotency_key: UUID,
    fingerprint: str,
    input_payload: object,
    correlation_request_id: str,
    now: datetime,
) -> UUID:
    """Insert a ``queued`` async request (``mode='async'``, ``lease_epoch = 0``), return its id.

    The caller publishes ``ai.request_queued`` in the same transaction and commits. A second insert
    for the same workspace and key violates the unique index; the caller handles that race.
    """
    if requested_by_user_id is not None:
        _uuid("requested_by_user_id", requested_by_user_id)
    if actor_type not in _ACTORS:
        raise ValueError("actor_type must be 'user', 'system' or 'worker'")
    if task not in _TASKS:
        raise ValueError("task is not a registered task")
    _check_schema(task, output_schema_name, output_schema_version)
    validate_instructions_version(instructions_version)
    _uuid("workspace_id", workspace_id)
    _uuid("idempotency_key", idempotency_key)
    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
        raise ValueError("fingerprint must be a 64-character digest")
    if not isinstance(correlation_request_id, str) or not correlation_request_id:
        raise ValueError("correlation_request_id must be a non-empty string")
    _aware("now", now)

    request_id = new_uuid7(now)
    await session.execute(
        text(_INSERT_ASYNC),
        {
            "id": request_id,
            "scope": "workspace",
            "workspace_id": workspace_id,
            "requested_by_user_id": requested_by_user_id,
            "actor_type": actor_type,
            "task": task,
            "schema_name": output_schema_name,
            "schema_version": output_schema_version,
            "instructions_version": instructions_version,
            "idempotency_key": idempotency_key,
            "fingerprint": fingerprint,
            "input_payload": json.dumps(input_payload, separators=(",", ":"), default=str),
            "correlation": correlation_request_id,
            "now": now,
        },
    )
    return request_id


# --------------------------------------------------------------------------------------------
# Async execution: claim, heartbeat, fence, completion (T-029, spec 8.1)
# --------------------------------------------------------------------------------------------


class LeaseLostError(Exception):
    """The worker no longer owns the request (spec 8.1, E-1). Carries no content."""

    def __init__(self) -> None:
        super().__init__("The request lease is no longer held")


@dataclass(frozen=True, slots=True)
class LeaseFence:
    """The identity a worker keeps for one execution: request, worker and the claimed epoch."""

    request_id: UUID
    worker_id: str
    epoch: int


@dataclass(frozen=True, slots=True)
class AsyncExecutionView:
    """What a worker loads after claiming: persisted data, never a workspace from a payload."""

    id: UUID
    workspace_id: UUID
    task: str
    output_schema_version: int
    input_payload: dict[str, Any]
    correlation_request_id: str


@dataclass(frozen=True, slots=True)
class AsyncCompletion:
    """The figures of a request that this call completed, for the completion event."""

    workspace_id: UUID
    task: str
    output_schema_name: str
    output_schema_version: int
    attempts: int
    input_units: int
    output_units: int
    cost_micro_usd: int


# The claim of spec 8.1: one conditional UPDATE. Zero rows means another worker owns the request,
# or it is already terminal. The epoch strictly increases with every claim.
_CLAIM = """
UPDATE ai_requests
SET status = 'running',
    lease_owner = :worker,
    lease_epoch = lease_epoch + 1,
    lease_expires_at = :expires_at,
    heartbeat_at = :now,
    attempt_count = attempt_count + 1,
    started_at = COALESCE(started_at, :now),
    updated_at = :now
WHERE id = :id AND mode = 'async'
  AND (status = 'queued' OR (status = 'running' AND lease_expires_at < :now))
RETURNING lease_epoch
"""

_HEARTBEAT = """
UPDATE ai_requests
SET heartbeat_at = :now, lease_expires_at = :expires_at, updated_at = :now
WHERE id = :id AND lease_owner = :worker AND lease_epoch = :epoch AND status = 'running'
RETURNING id
"""

# The fence statement that opens every reservation and settlement transaction (spec 8.1, E-1).
_FENCE = """
UPDATE ai_requests SET updated_at = :now
WHERE id = :id AND lease_owner = :worker AND lease_epoch = :epoch AND status = 'running'
RETURNING id
"""

_SELECT_EXECUTION = """
SELECT id, workspace_id, task, output_schema_version, input_payload, correlation_request_id
FROM ai_requests WHERE id = :id
"""

_LAST_ATTEMPT_NO = (
    "SELECT COALESCE(MAX(attempt_no), 0) FROM ai_usage_records WHERE request_id = :id"
)

_SETTLED_COUNT = (
    "(SELECT count(*) FROM ai_usage_records u "
    "WHERE u.request_id = r.id AND u.status IN ('succeeded', 'failed', 'abandoned'))"
)

# Like ``_COMPLETE`` but fenced on the lease, clearing it, and returning the event figures.
_COMPLETE_FENCED = f"""
UPDATE ai_requests r
SET status = :status,
    error_code = :error_code,
    completed_at = :now,
    routing_version = COALESCE(:routing_version, r.routing_version),
    output_payload = COALESCE(CAST(:output_payload AS jsonb), r.output_payload),
    input_units = {_SUM_OF.format(column="input_units")},
    output_units = {_SUM_OF.format(column="output_units")},
    cost_micro_usd = {_SUM_OF.format(column="cost_micro_usd")},
    lease_owner = NULL,
    lease_expires_at = NULL,
    updated_at = :now
WHERE r.id = :id AND r.status = 'running' AND r.lease_owner = :worker AND r.lease_epoch = :epoch
RETURNING r.workspace_id, r.task, r.output_schema_name, r.output_schema_version,
          r.input_units, r.output_units, r.cost_micro_usd, {_SETTLED_COUNT} AS attempts
"""


def _check_lease_args(worker_id: object, lease_seconds: object) -> None:
    if not isinstance(worker_id, str) or not worker_id:
        raise ValueError("worker_id must be a non-empty string")
    if type(lease_seconds) is not int or lease_seconds <= 0:
        raise ValueError("lease_seconds must be a positive int")


async def claim_async_request(
    session: AsyncSession,
    request_id: UUID,
    *,
    worker_id: str,
    now: datetime,
    lease_seconds: int,
) -> int | None:
    """Claim a ``queued`` request, or a ``running`` one whose lease lapsed; return the new epoch.

    Returns ``None`` when no row matched (a live lease, a terminal request or an unknown id): the
    caller returns without effect (spec 8.1).
    """
    _uuid("request_id", request_id)
    _check_lease_args(worker_id, lease_seconds)
    _aware("now", now)
    row = (
        await session.execute(
            text(_CLAIM),
            {
                "id": request_id,
                "worker": worker_id,
                "now": now,
                "expires_at": now + timedelta(seconds=lease_seconds),
            },
        )
    ).first()
    return None if row is None else int(row.lease_epoch)


async def heartbeat_async_request(
    session: AsyncSession,
    request_id: UUID,
    *,
    worker_id: str,
    epoch: int,
    now: datetime,
    lease_seconds: int,
) -> bool:
    """Extend the lease; False (and no change) when the worker or epoch is no longer current."""
    _uuid("request_id", request_id)
    _check_lease_args(worker_id, lease_seconds)
    if type(epoch) is not int or epoch < 1:
        raise ValueError("epoch must be a positive int")
    _aware("now", now)
    result = await session.execute(
        text(_HEARTBEAT),
        {
            "id": request_id,
            "worker": worker_id,
            "epoch": epoch,
            "now": now,
            "expires_at": now + timedelta(seconds=lease_seconds),
        },
    )
    return result.first() is not None


async def hold_lease(session: AsyncSession, fence: LeaseFence, now: datetime) -> None:
    """Open a transaction with the fence statement (spec 8.1); raise ``LeaseLostError`` on 0 rows.

    The UPDATE also locks the request row, so within one transaction the lock order is the request
    row first, then its usage and budget rows.
    """
    _aware("now", now)
    result = await session.execute(
        text(_FENCE),
        {"id": fence.request_id, "worker": fence.worker_id, "epoch": fence.epoch, "now": now},
    )
    if result.first() is None:
        raise LeaseLostError()


async def load_async_execution(session: AsyncSession, request_id: UUID) -> AsyncExecutionView:
    """Read what execution needs from the row. The payload stays in memory and is never logged."""
    _uuid("request_id", request_id)
    row = (await session.execute(text(_SELECT_EXECUTION), {"id": request_id})).one()
    if row.workspace_id is None or not isinstance(row.input_payload, dict):
        raise ValueError("an async request needs a workspace and an input payload")
    return AsyncExecutionView(
        id=row.id,
        workspace_id=row.workspace_id,
        task=row.task,
        output_schema_version=row.output_schema_version,
        input_payload=row.input_payload,
        correlation_request_id=row.correlation_request_id,
    )


async def last_attempt_no(session: AsyncSession, request_id: UUID) -> int:
    """The highest ``attempt_no`` of the request's usage records (0 when it has none)."""
    _uuid("request_id", request_id)
    return int((await session.execute(text(_LAST_ATTEMPT_NO), {"id": request_id})).scalar_one())


async def complete_async_request(
    session: AsyncSession,
    fence: LeaseFence,
    *,
    status: str,
    error_code: str | None,
    output_payload: dict[str, Any] | None = None,
    routing_version: str | None = None,
    now: datetime,
) -> AsyncCompletion | None:
    """Complete the request in ONE statement fenced on the lease; ``None`` when it was not ours.

    Same rules as ``complete_request``, and the lease is cleared. ``None`` means 0 rows matched: the
    worker was fenced out or the request was already completed, so nothing changed.
    """
    if status not in _COMPLETION_STATUSES:
        raise ValueError("status must be 'succeeded' or 'failed'")
    if status == "succeeded":
        if error_code is not None:
            raise ValueError("a succeeded request must not have an error_code")
    elif not isinstance(error_code, str) or error_code not in _ERROR_CODES:
        raise ValueError("a failed request needs a valid error_code")
    payload_json: str | None = None
    if output_payload is not None:
        if status != "succeeded":
            raise ValueError("only a succeeded request may carry an output_payload")
        payload_json = _output_json(output_payload)
    _aware("now", now)
    row = (
        await session.execute(
            text(_COMPLETE_FENCED),
            {
                "id": fence.request_id,
                "worker": fence.worker_id,
                "epoch": fence.epoch,
                "status": status,
                "error_code": error_code,
                "now": now,
                "routing_version": routing_version,
                "output_payload": payload_json,
            },
        )
    ).first()
    if row is None:
        return None
    return AsyncCompletion(
        workspace_id=row.workspace_id,
        task=row.task,
        output_schema_name=row.output_schema_name,
        output_schema_version=row.output_schema_version,
        attempts=int(row.attempts),
        input_units=int(row.input_units),
        output_units=int(row.output_units),
        cost_micro_usd=int(row.cost_micro_usd),
    )


# --------------------------------------------------------------------------------------------
# Reaper statements (T-029, spec 8.2)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExpiredLease:
    """A ``running`` async request whose lease ended long ago, as the reaper read it."""

    id: UUID
    lease_epoch: int
    lease_expires_at: datetime
    attempt_count: int


# Candidates only: the reaper reads them, then acts through a separate conditional statement, so a
# row that changes in between is simply not affected. ``lease_expires_at`` is compared to a cutoff
# the caller computes as ``now - lease_seconds`` (the grace period of spec 8.2).
_SELECT_EXPIRED = """
SELECT id, lease_epoch, lease_expires_at, attempt_count
FROM ai_requests
WHERE mode = 'async' AND status = 'running' AND lease_expires_at < :cutoff
ORDER BY lease_expires_at
LIMIT :batch
"""

# ``queued_at`` is set by ``submit``; the ``ix_ai_requests_queued_at`` index serves this scan.
_SELECT_QUEUED_STALE = """
SELECT id FROM ai_requests
WHERE mode = 'async' AND status = 'queued' AND queued_at < :cutoff
ORDER BY queued_at
LIMIT :batch
"""

# The record's request decides the age threshold (spec 8.2): async 2 x the lease, sync 420 s.
_SELECT_STALE_RECORDS = """
SELECT u.id
FROM ai_usage_records u JOIN ai_requests r ON r.id = u.request_id
WHERE u.status = 'reserved'
  AND ((r.mode = 'async' AND u.started_at < :async_cutoff)
    OR (r.mode = 'sync' AND u.started_at < :sync_cutoff))
ORDER BY u.started_at
LIMIT :batch
"""

_SELECT_STALE_SYNC = """
SELECT id FROM ai_requests
WHERE mode = 'sync' AND status = 'running' AND started_at < :cutoff
ORDER BY started_at
LIMIT :batch
"""

# Conditioned on the epoch and the lease end the reaper read, so it cannot overwrite a newer claim.
_FAIL_EXPIRED = f"""
UPDATE ai_requests r
SET status = 'failed',
    error_code = 'execution_abandoned',
    completed_at = :now,
    input_units = {_SUM_OF.format(column="input_units")},
    output_units = {_SUM_OF.format(column="output_units")},
    cost_micro_usd = {_SUM_OF.format(column="cost_micro_usd")},
    lease_owner = NULL,
    lease_expires_at = NULL,
    updated_at = :now
WHERE r.id = :id AND r.mode = 'async' AND r.status = 'running'
  AND r.lease_epoch = :epoch AND r.lease_expires_at = :lease_expires_at
RETURNING r.workspace_id, r.task, r.output_schema_name, r.output_schema_version,
          r.input_units, r.output_units, r.cost_micro_usd, {_SETTLED_COUNT} AS attempts
"""

# A sync request has no lease, so its age (``started_at``) is the only guard. The status check makes
# the update a no-op for a request that finished after the reaper listed it.
_FAIL_STALE_SYNC = f"""
UPDATE ai_requests r
SET status = 'failed',
    error_code = 'execution_abandoned',
    completed_at = :now,
    input_units = {_SUM_OF.format(column="input_units")},
    output_units = {_SUM_OF.format(column="output_units")},
    cost_micro_usd = {_SUM_OF.format(column="cost_micro_usd")},
    updated_at = :now
WHERE r.id = :id AND r.mode = 'sync' AND r.status = 'running' AND r.started_at < :cutoff
RETURNING r.id
"""


def _batch(batch: object) -> int:
    if type(batch) is not int or batch <= 0:
        raise ValueError("batch must be a positive int")
    return batch


async def find_expired_leases(
    session: AsyncSession, *, cutoff: datetime, batch: int
) -> list[ExpiredLease]:
    """``running`` async requests whose lease ended before ``cutoff`` (oldest first)."""
    _aware("cutoff", cutoff)
    rows = await session.execute(text(_SELECT_EXPIRED), {"cutoff": cutoff, "batch": _batch(batch)})
    return [
        ExpiredLease(
            id=row.id,
            lease_epoch=int(row.lease_epoch),
            lease_expires_at=row.lease_expires_at,
            attempt_count=int(row.attempt_count),
        )
        for row in rows
    ]


async def find_stale_queued(session: AsyncSession, *, cutoff: datetime, batch: int) -> list[UUID]:
    """Ids of ``queued`` async requests submitted before ``cutoff`` (a lost job message)."""
    _aware("cutoff", cutoff)
    rows = await session.execute(
        text(_SELECT_QUEUED_STALE), {"cutoff": cutoff, "batch": _batch(batch)}
    )
    return [row.id for row in rows]


async def find_stale_reserved_records(
    session: AsyncSession, *, async_cutoff: datetime, sync_cutoff: datetime, batch: int
) -> list[UUID]:
    """Ids of ``reserved`` usage records older than the threshold of their request's mode."""
    _aware("async_cutoff", async_cutoff)
    _aware("sync_cutoff", sync_cutoff)
    rows = await session.execute(
        text(_SELECT_STALE_RECORDS),
        {"async_cutoff": async_cutoff, "sync_cutoff": sync_cutoff, "batch": _batch(batch)},
    )
    return [row.id for row in rows]


async def find_stale_sync_requests(
    session: AsyncSession, *, cutoff: datetime, batch: int
) -> list[UUID]:
    """Ids of ``sync`` requests still ``running`` since before ``cutoff``."""
    _aware("cutoff", cutoff)
    rows = await session.execute(
        text(_SELECT_STALE_SYNC), {"cutoff": cutoff, "batch": _batch(batch)}
    )
    return [row.id for row in rows]


async def fail_expired_request(
    session: AsyncSession,
    request_id: UUID,
    *,
    epoch: int,
    lease_expires_at: datetime,
    now: datetime,
) -> AsyncCompletion | None:
    """End an abandoned async request ``failed`` / ``execution_abandoned`` in ONE statement.

    It matches only the claim the reaper read (``lease_epoch`` and ``lease_expires_at``), so it
    cannot overwrite a newer claim (INV-28). ``None`` means 0 rows: nothing changed and the caller
    publishes nothing. Otherwise the caller publishes ``ai.request_failed`` in the same transaction.
    """
    _uuid("request_id", request_id)
    if type(epoch) is not int or epoch < 1:
        raise ValueError("epoch must be a positive int")
    _aware("lease_expires_at", lease_expires_at)
    _aware("now", now)
    row = (
        await session.execute(
            text(_FAIL_EXPIRED),
            {"id": request_id, "epoch": epoch, "lease_expires_at": lease_expires_at, "now": now},
        )
    ).first()
    if row is None:
        return None
    return AsyncCompletion(
        workspace_id=row.workspace_id,
        task=row.task,
        output_schema_name=row.output_schema_name,
        output_schema_version=row.output_schema_version,
        attempts=int(row.attempts),
        input_units=int(row.input_units),
        output_units=int(row.output_units),
        cost_micro_usd=int(row.cost_micro_usd),
    )


async def fail_stale_sync_request(
    session: AsyncSession, request_id: UUID, *, cutoff: datetime, now: datetime
) -> bool:
    """End a sync request that stayed ``running`` past ``cutoff`` (spec 8.2, I); no event."""
    _uuid("request_id", request_id)
    _aware("cutoff", cutoff)
    _aware("now", now)
    result = await session.execute(
        text(_FAIL_STALE_SYNC), {"id": request_id, "cutoff": cutoff, "now": now}
    )
    return result.first() is not None
