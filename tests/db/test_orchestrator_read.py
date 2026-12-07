"""T-029 follow-up F2: ``get_status`` and ``get_output`` (database).

Covers spec 5.2 (the read operations) and spec 15 (authorization): a request of another workspace
raises ``NotFound`` and never reveals that it exists, ``get_output`` raises ``Conflict`` unless the
request ``succeeded`` and ``NotFound`` once the content was purged, ``get_status`` carries no
output, and no content reaches an error. AC-50 is only partly in reach (its purge job does not
exist): the purged state is made by hand, so the "after purge" clause is covered for the reads and
not for the purge job. Synthetic text only.

Interface pinned here (follow-up F2, owner approved 2026-12-07):

* ``await orchestrator.get_status(ctx, request_id) -> AiRequestStatus``;
* ``await orchestrator.get_output(ctx, request_id) -> BaseModel`` (a validated instance of the
  registered output schema);
* both compare ``request.workspace_id`` with ``ctx.workspace_id`` first, so a foreign request and an
  unknown id raise the same ``NotFound`` with the same fixed text (no existence leak), also when the
  foreign request is not ``succeeded``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.ai_platform import (
    AiCallContext,
    AiRequestStatus,
    AiTaskName,
    AiTaskRequest,
    ScriptedResponse,
)
from app.ai_platform.orchestrator import AiOrchestrator
from app.core import Conflict, FakeClock, NotFound, Settings
from tests.helpers.ai_request_db_env import AiDbEnv, build_env
from tests.helpers.orchestrator_db import VALID_OUTPUT_JSON, OutputForTests, build_orchestrator

pytestmark = pytest.mark.db

TASK = AiTaskName.GENERATE_HOOK_VARIATIONS
LABEL = "hooks.v3"
SENTINEL = "SENTINEL-READ-3b7e"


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


def _request() -> AiTaskRequest:
    return AiTaskRequest(task=TASK, instructions=SENTINEL, instructions_version=LABEL)


def _ok() -> ScriptedResponse:
    return ScriptedResponse.ok(VALID_OUTPUT_JSON, input_units=1000, output_units=200)


def _ctx(workspace_id: UUID) -> AiCallContext:
    return AiCallContext.for_worker(workspace_id=workspace_id, request_id="req-read")


async def _submit(orchestrator: AiOrchestrator, workspace_id: UUID) -> UUID:
    status = await orchestrator.submit(_ctx(workspace_id), _request(), idempotency_key=uuid4())
    return status.request_id


async def _succeeded(env: AiDbEnv, workspace_id: UUID) -> tuple[AiOrchestrator, UUID]:
    orchestrator, _ = build_orchestrator(env, env.clock(), script=[_ok()])
    request_id = await _submit(orchestrator, workspace_id)
    await orchestrator.execute_request(request_id, worker_id="w-read")
    return orchestrator, request_id


async def _purge(env: AiDbEnv, request_id: UUID, clock: FakeClock) -> None:
    """What the purge job (spec 8.3, not built yet) would leave behind, set by hand."""
    async with env.sessions() as session, session.begin():
        await session.execute(
            text(
                "UPDATE ai_requests SET input_payload = NULL, output_payload = NULL, "
                "content_purged_at = :now WHERE id = :id"
            ),
            {"id": request_id, "now": clock.now()},
        )


# ---- get_status ---------------------------------------------------------------------------------


async def test_status_of_a_queued_request_has_zero_usage_and_no_output(env: AiDbEnv) -> None:
    """Spec 5.2: ``get_status`` reports ``queued`` with zero usage; the type has no output field."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    request_id = await _submit(orchestrator, workspace_id)

    status = await orchestrator.get_status(_ctx(workspace_id), request_id)

    assert isinstance(status, AiRequestStatus)
    assert (status.request_id, status.task, status.status) == (request_id, TASK, "queued")
    assert status.error_code is None
    assert status.usage.call_count == 0 and status.usage.cost_micro_usd == 0
    assert "output" not in AiRequestStatus.model_fields


async def test_status_of_a_succeeded_request_reports_its_usage(env: AiDbEnv) -> None:
    """Spec 5.2: after execution the status is ``succeeded`` with the settled usage."""
    workspace_id = await env.new_workspace()
    orchestrator, request_id = await _succeeded(env, workspace_id)

    status = await orchestrator.get_status(_ctx(workspace_id), request_id)

    assert status.status == "succeeded" and status.error_code is None
    assert status.usage.call_count == 1
    assert status.usage.input_units == 1000 and status.usage.output_units == 200
    assert status.usage.cost_micro_usd > 0


async def test_status_of_a_failed_request_carries_the_error_code(env: AiDbEnv) -> None:
    """Spec 5.2: a request that ended ``failed`` reports its fixed error code."""
    workspace_id = await env.new_workspace()
    # No provider key: the request ends ``failed`` with ``provider_not_configured``.
    orchestrator, _ = build_orchestrator(env, env.clock(), key=None)
    request_id = await _submit(orchestrator, workspace_id)
    await orchestrator.execute_request(request_id, worker_id="w-read")

    status = await orchestrator.get_status(_ctx(workspace_id), request_id)

    assert (status.status, status.error_code) == ("failed", "provider_not_configured")


async def test_status_of_a_sync_request_is_unchanged(env: AiDbEnv) -> None:
    """Spec 5.2: sync rows stay readable through ``get_status`` (existing behavior)."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock(), script=[_ok()])
    result = await orchestrator.run(_ctx(workspace_id), _request())

    status = await orchestrator.get_status(_ctx(workspace_id), result.request_id)

    assert status.status == "succeeded" and status.usage.call_count == 1


async def test_status_of_another_workspace_or_an_unknown_id_is_the_same_not_found(
    env: AiDbEnv,
) -> None:
    """Spec 5.2 and 15: a foreign request and an unknown id are indistinguishable."""
    owner = await env.new_workspace()
    other = await env.new_workspace()
    orchestrator, request_id = await _succeeded(env, owner)

    with pytest.raises(NotFound) as foreign:
        await orchestrator.get_status(_ctx(other), request_id)
    with pytest.raises(NotFound) as unknown:
        await orchestrator.get_status(_ctx(other), uuid4())

    assert str(foreign.value) == str(unknown.value)
    assert str(request_id) not in str(foreign.value)


async def test_a_system_context_cannot_read_a_workspace_request(env: AiDbEnv) -> None:
    """Spec 15: the workspace comparison also refuses a context with no workspace."""
    owner = await env.new_workspace()
    orchestrator, request_id = await _succeeded(env, owner)
    system = AiCallContext.system(request_id="req-system")

    with pytest.raises(NotFound):
        await orchestrator.get_status(system, request_id)
    with pytest.raises(NotFound):
        await orchestrator.get_output(system, request_id)


# ---- get_output ---------------------------------------------------------------------------------


async def test_output_of_a_succeeded_request_is_the_validated_schema_instance(
    env: AiDbEnv,
) -> None:
    """Spec 5.2: ``get_output`` returns an instance of the registered output schema."""
    workspace_id = await env.new_workspace()
    orchestrator, request_id = await _succeeded(env, workspace_id)

    output = await orchestrator.get_output(_ctx(workspace_id), request_id)

    assert isinstance(output, OutputForTests)
    assert output.value == "ok"


@pytest.mark.parametrize("final", ["queued", "failed"])
async def test_output_of_a_request_that_did_not_succeed_is_a_conflict(
    env: AiDbEnv, final: str
) -> None:
    """Spec 5.2: ``Conflict`` unless the request ``succeeded`` (queued and failed both refuse)."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock(), key=None)
    request_id = await _submit(orchestrator, workspace_id)
    if final == "failed":
        await orchestrator.execute_request(request_id, worker_id="w-read")

    with pytest.raises(Conflict) as refused:
        await orchestrator.get_output(_ctx(workspace_id), request_id)

    assert SENTINEL not in str(refused.value)


async def test_output_of_another_workspace_is_not_found_even_when_not_succeeded(
    env: AiDbEnv,
) -> None:
    """Spec 5.2 and 15: the workspace check comes before the status check, so a foreign queued
    request answers ``NotFound`` and not ``Conflict`` (which would reveal that it exists)."""
    owner = await env.new_workspace()
    other = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock())
    queued_id = await _submit(orchestrator, owner)
    done, succeeded_id = await _succeeded(env, owner)

    with pytest.raises(NotFound):
        await orchestrator.get_output(_ctx(other), queued_id)
    with pytest.raises(NotFound):
        await done.get_output(_ctx(other), succeeded_id)
    with pytest.raises(NotFound):
        await orchestrator.get_output(_ctx(other), uuid4())


async def test_after_purge_output_is_not_found_and_status_still_works(env: AiDbEnv) -> None:
    """Spec 5.2 and 8.3 (the reads only; the purge job itself is not built): ``get_output`` raises
    ``NotFound`` after the content is gone and ``get_status`` still reports the final status and
    usage."""
    workspace_id = await env.new_workspace()
    orchestrator, request_id = await _succeeded(env, workspace_id)
    await _purge(env, request_id, env.clock())

    with pytest.raises(NotFound):
        await orchestrator.get_output(_ctx(workspace_id), request_id)
    status = await orchestrator.get_status(_ctx(workspace_id), request_id)

    assert status.status == "succeeded" and status.usage.call_count == 1


async def test_output_of_a_sync_request_is_not_found_because_none_is_stored(env: AiDbEnv) -> None:
    """Spec 5.2: sync results are returned to the caller and not stored, so there is no output to
    read; ``get_output`` answers ``NotFound`` (decision recorded in the F2 record)."""
    workspace_id = await env.new_workspace()
    orchestrator, _ = build_orchestrator(env, env.clock(), script=[_ok()])
    result = await orchestrator.run(_ctx(workspace_id), _request())

    with pytest.raises(NotFound):
        await orchestrator.get_output(_ctx(workspace_id), result.request_id)


async def test_a_stored_output_that_no_longer_fits_its_schema_leaks_no_content(
    env: AiDbEnv,
) -> None:
    """INV-18 to INV-20: if the stored output cannot be validated, the error is a fixed text and
    never echoes the stored value."""
    workspace_id = await env.new_workspace()
    orchestrator, request_id = await _succeeded(env, workspace_id)
    async with env.sessions() as session, session.begin():
        await session.execute(
            text("UPDATE ai_requests SET output_payload = CAST(:p AS jsonb) WHERE id = :id"),
            {"id": request_id, "p": f'{{"unexpected": "{SENTINEL}"}}'},
        )

    with pytest.raises(Exception) as raised:  # noqa: PT011 (the class is part of the check below)
        await orchestrator.get_output(_ctx(workspace_id), request_id)

    assert SENTINEL not in str(raised.value) and SENTINEL not in repr(raised.value)
    assert SENTINEL not in "".join(str(arg) for arg in raised.value.args)
    cause: Any = raised.value.__cause__
    assert cause is None or SENTINEL not in str(cause)
