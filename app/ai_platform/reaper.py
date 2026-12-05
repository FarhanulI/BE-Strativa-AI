"""``ai_platform.reap_stale_requests`` v1 (spec 8.2, T-029 decision D-A (a)).

The reaper is the safety net for the async path. It repairs what a crashed or stalled worker, or a
lost job message, leaves behind:

* a ``reserved`` usage record nobody will settle (its estimate is charged, never undercounted);
* a ``running`` request whose lease lapsed (re-enqueued, or failed after too many attempts);
* a ``queued`` request whose job message was lost (re-enqueued);
* a ``sync`` request stuck in ``running`` (failed quietly, no event).

Every effect is one conditional statement, so re-running a bucket or running it concurrently
re-evaluates the same predicates and gives the same outcome. Time comes from the injected clock
(INV-22). There is no scheduler and no cron CLI here (T-008-D); a job or a test calls the handler.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai_platform import request_repository as request_repo
from app.ai_platform.budget_coordinator import BudgetCoordinator
from app.ai_platform.config import AiPlatformConfig
from app.ai_platform.errors import AiErrorCode
from app.ai_platform.events import AI_REQUEST_AGGREGATE, AiRequestFailed
from app.ai_platform.jobs import JobEnqueuer, execute_job
from app.core import Clock
from app.events_outbox import publish

# The queue's own ``max_attempts`` (spec 8.1): no re-enqueue after this many claims.
MAX_EXECUTION_ATTEMPTS = 5
# At most this many rows per category per run, so one run stays short. A backlog is cleared by the
# following runs (the CLI of 8.5 runs once per minute).
_BATCH = 200


@dataclass(frozen=True, slots=True)
class ReapSummary:
    """What one run did. Counts only, so it is safe to log."""

    requeued_expired: int = 0
    requeued_queued: int = 0
    failed_expired: int = 0
    failed_sync: int = 0
    abandoned_records: int = 0


class AiReaper:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        config: AiPlatformConfig,
        clock: Clock,
        budgets: BudgetCoordinator,
        queue: JobEnqueuer,
    ) -> None:
        self._sessions = sessions
        self._config = config
        self._clock = clock
        self._budgets = budgets
        self._queue = queue

    async def reap_stale_requests(self, bucket: str) -> ReapSummary:
        """Evaluate the predicates of spec 8.2 once.

        ``bucket`` is the job's idempotency key; the effects are conditional statements and do not
        depend on it, so any repeat or concurrent run of a bucket changes nothing more.
        """
        del bucket
        now = self._clock.now()
        cfg = self._config

        # Order matters. Stale records are abandoned first so that a request ended further down
        # already counts those abandoned estimates in its totals (the completion statement sums
        # settled rows only). The sync request is ended right after its record for the same reason.
        abandoned = await self._abandon_stale_records(now)
        failed_sync = await self._fail_stale_sync(now)

        # A lease that ended more than ``lease_seconds`` ago: the worker is presumed dead. The grace
        # period equals the lease, so a worker that is merely slow to heartbeat is not re-run early.
        requeued_expired = failed_expired = 0
        async with self._sessions() as session, session.begin():
            expired = await request_repo.find_expired_leases(
                session, cutoff=now - timedelta(seconds=cfg.lease_seconds), batch=_BATCH
            )
        for lease in expired:
            if lease.attempt_count < MAX_EXECUTION_ATTEMPTS:
                # The request stays ``running``. The next claim finds the lapsed lease, takes it
                # with a higher epoch and so fences the dead worker out (INV-28).
                await self._queue.enqueue(execute_job(lease.id))
                requeued_expired += 1
            elif await self._fail_expired(lease, now):
                failed_expired += 1

        # A request still ``queued`` after ``queued_stale_seconds``: its job message was probably
        # lost. Re-enqueueing is safe even if the message was only slow, because a second job for
        # the same request fails the claim and returns without effect (INV-16).
        async with self._sessions() as session, session.begin():
            queued = await request_repo.find_stale_queued(
                session, cutoff=now - timedelta(seconds=cfg.queued_stale_seconds), batch=_BATCH
            )
        for request_id in queued:
            await self._queue.enqueue(execute_job(request_id))

        return ReapSummary(
            requeued_expired=requeued_expired,
            requeued_queued=len(queued),
            failed_expired=failed_expired,
            failed_sync=failed_sync,
            abandoned_records=abandoned,
        )

    async def _abandon_stale_records(self, now: datetime) -> int:
        """Abandon ``reserved`` records past their threshold, charging their estimate (INV-14).

        The threshold depends on the request's mode (async: 2 x the lease, sync: 420 s) and is
        chosen so that no live call can still own the record: every call is bounded by its request
        deadline. The async threshold does not look at the lease, so it also covers the record of a
        fenced worker whose request a newer claim now owns (spec 8.1, 8.2).
        """
        cfg = self._config
        async with self._sessions() as session, session.begin():
            record_ids = await request_repo.find_stale_reserved_records(
                session,
                async_cutoff=now - timedelta(seconds=cfg.async_reserved_stale_seconds),
                sync_cutoff=now - timedelta(seconds=cfg.sync_stale_after_seconds),
                batch=_BATCH,
            )
        # ``abandon_call`` is one statement per record (usage row and budget row change together)
        # and flips only a record that is still ``reserved``. If another reaper run or a settling
        # worker got there first it returns False, so a record is charged at most once.
        abandoned = 0
        for record_id in record_ids:
            if await self._budgets.abandon_call(record_id):
                abandoned += 1
        return abandoned

    async def _fail_stale_sync(self, now: datetime) -> int:
        """End sync requests ``running`` for over ``sync_stale_after_seconds`` (spec 8.2, I).

        A sync caller already received an error or lost its connection, so no event is published
        (spec 7: events are for async requests only).
        """
        cutoff = now - timedelta(seconds=self._config.sync_stale_after_seconds)
        async with self._sessions() as session, session.begin():
            request_ids = await request_repo.find_stale_sync_requests(
                session, cutoff=cutoff, batch=_BATCH
            )
        failed = 0
        for request_id in request_ids:
            # One short transaction per request. The statement re-checks status and age, so a
            # request that finished meanwhile is left alone.
            async with self._sessions() as session, session.begin():
                if await request_repo.fail_stale_sync_request(
                    session, request_id, cutoff=cutoff, now=now
                ):
                    failed += 1
        return failed

    async def _fail_expired(self, lease: request_repo.ExpiredLease, now: datetime) -> bool:
        """End an abandoned async request ``failed`` / ``execution_abandoned`` and tell consumers.

        The update and the ``ai.request_failed`` event are one transaction. The update is
        conditioned on the epoch and lease end the reaper read, so if a worker claimed the request
        in the meantime it matches 0 rows, nothing is written and no event is published.
        """
        async with self._sessions() as session, session.begin():
            done = await request_repo.fail_expired_request(
                session,
                lease.id,
                epoch=lease.lease_epoch,
                lease_expires_at=lease.lease_expires_at,
                now=now,
            )
            if done is None:
                return False
            await publish(
                session,
                AiRequestFailed(
                    aggregate_type=AI_REQUEST_AGGREGATE,
                    aggregate_id=lease.id,
                    workspace_id=done.workspace_id,
                    occurred_at=now,
                    task=done.task,
                    error_code=AiErrorCode.EXECUTION_ABANDONED.value,
                    attempts=done.attempts,
                    cost_micro_usd=done.cost_micro_usd,
                ),
            )
            return True
