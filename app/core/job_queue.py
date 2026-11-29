"""Bounded in-memory job queue with atomic reservation (T02.7, T02.8, FR-14).

Single submissions use the configured per-user cap. A batch reserves all of its links at once,
but only its first unfinished job is eligible for a worker. The rest count toward the same global
waiting limit as single jobs. Synchronous submission keeps the queue checks and SQLite reservation
atomic with respect to other handlers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from app.core.contracts import TERMINAL_STATES, ExtractionRequest, JobRecord, JobState
from app.core.errors import IllegalTransitionError
from app.core.url_validator import ValidatedUrl
from app.storage.db import Database, ReserveOutcome

log = logging.getLogger(__name__)
MAX_BATCH_LINKS = 20


@dataclass(frozen=True)
class BatchPosition:
    number: int
    total: int


@dataclass(eq=False)
class JobHandle:
    job: JobRecord
    request: ExtractionRequest
    validated: ValidatedUrl
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    batch: BatchPosition | None = None


class SubmitStatus(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    USER_BUSY = "user_busy"
    QUEUE_FULL = "queue_full"


@dataclass(frozen=True)
class SubmitResult:
    status: SubmitStatus
    handle: JobHandle | None = None


class CancelKind(StrEnum):
    NOTHING = "nothing"
    QUEUED = "queued"
    RUNNING = "running"


@dataclass(frozen=True)
class CancelResult:
    kind: CancelKind
    handle: JobHandle | None = None
    queued_cancelled: int = 0


class Runner(Protocol):
    """Anything with `async run(handle)`; implemented by `app.core.worker.JobRunner`."""

    async def run(self, handle: JobHandle) -> None: ...


class JobQueue:
    def __init__(
        self,
        db: Database,
        *,
        max_queue_size: int,
        max_active_per_user: int,
        max_concurrent: int,
    ) -> None:
        self._db = db
        self._max_queue = max_queue_size
        self._max_per_user = max_active_per_user
        self._max_concurrent = max_concurrent
        self._ready: asyncio.Queue[str] = asyncio.Queue()
        self._waiting: OrderedDict[str, JobHandle] = OrderedDict()
        self._running: dict[str, JobHandle] = {}
        self._workers: list[asyncio.Task[None]] = []

    # ------------------------------------------------------------------ introspection
    @property
    def waiting_count(self) -> int:
        return len(self._waiting)

    @property
    def running_count(self) -> int:
        return len(self._running)

    def active_for(self, owner_id: int) -> JobHandle | None:
        for pool in (self._running, self._waiting):
            for handle in pool.values():
                if handle.job.owner_id == owner_id:
                    return handle
        return None

    def handle_for(self, job_id: str) -> JobHandle | None:
        return self._running.get(job_id) or self._waiting.get(job_id)

    # ------------------------------------------------------------------ submit / cancel
    def submit(self, job: JobRecord, request: ExtractionRequest, validated: ValidatedUrl) -> SubmitResult:
        if len(self._waiting) >= self._max_queue:
            return SubmitResult(SubmitStatus.QUEUE_FULL)
        active = self.active_for(job.owner_id)
        if active is not None and active.batch is not None:
            return SubmitResult(SubmitStatus.USER_BUSY)
        outcome = self._db.reserve_job(job, max_active_per_user=self._max_per_user)
        return self._accept((JobHandle(job=job, request=request, validated=validated),), outcome)

    def submit_batch(self, handles: Sequence[JobHandle]) -> SubmitResult:
        first = handles[0]
        if self._db.has_batch(first.job):
            return SubmitResult(SubmitStatus.DUPLICATE)
        if self.active_for(first.job.owner_id) is not None:
            return SubmitResult(SubmitStatus.USER_BUSY)
        if len(self._waiting) + len(handles) > self._max_queue:
            return SubmitResult(SubmitStatus.QUEUE_FULL)
        return self._accept(handles, self._db.reserve_batch([handle.job for handle in handles]))

    def _accept(self, handles: Sequence[JobHandle], outcome: ReserveOutcome) -> SubmitResult:
        if outcome is ReserveOutcome.DUPLICATE:
            return SubmitResult(SubmitStatus.DUPLICATE)
        if outcome is ReserveOutcome.USER_BUSY:
            return SubmitResult(SubmitStatus.USER_BUSY)
        first = handles[0]
        self._waiting.update((handle.job.id, handle) for handle in handles)
        self._ready.put_nowait(first.job.id)
        return SubmitResult(SubmitStatus.ACCEPTED, first)

    def _queued_batch(self, owner_id: int) -> Iterator[JobHandle]:
        return (
            handle for handle in self._waiting.values() if handle.batch is not None and handle.job.owner_id == owner_id
        )

    def cancel_for_owner(self, owner_id: int) -> CancelResult:
        handle = self.active_for(owner_id)
        if handle is None:
            return CancelResult(CancelKind.NOTHING)

        job_id = handle.job.id
        running = job_id in self._running
        if handle.batch is not None:
            waiting = list(self._queued_batch(owner_id))
        else:
            waiting = [] if running else [handle]
        queued_ids = [queued.job.id for queued in waiting]
        current = self._db.get_job(job_id) if running else None
        starting = current is not None and current.state is JobState.QUEUED
        if starting:
            queued_ids.append(job_id)  # the worker took it but the runner has not entered RUNNING
        try:
            self._db.cancel_queued_jobs(queued_ids)
        except IllegalTransitionError:
            return CancelResult(CancelKind.NOTHING)
        for queued in waiting:
            del self._waiting[queued.job.id]
            queued.cancel_event.set()
        if current is not None and current.state not in TERMINAL_STATES:
            if not handle.cancel_event.is_set():
                handle.cancel_event.set()
                if handle.task is not None:
                    handle.task.cancel()
            # A task cancelled before its runner starts cannot send the final status itself.
            kind = CancelKind.QUEUED if starting else CancelKind.RUNNING
            return CancelResult(kind, handle, len(queued_ids))
        if waiting:
            return CancelResult(CancelKind.QUEUED, handle, len(waiting))
        return CancelResult(CancelKind.NOTHING)

    # ------------------------------------------------------------------ worker side
    async def next_job(self) -> JobHandle:
        """Wait for the next job that has not been cancelled while queued."""
        while True:
            job_id = await self._ready.get()
            handle = self._waiting.pop(job_id, None)
            if handle is None:
                continue  # cancelled while waiting
            self._running[job_id] = handle
            return handle

    def finish(self, handle: JobHandle, *, advance: bool = True) -> None:
        self._running.pop(handle.job.id, None)
        self._waiting.pop(handle.job.id, None)
        if advance and handle.batch is not None:
            following = next(self._queued_batch(handle.job.owner_id), None)
            if following is not None:
                self._ready.put_nowait(following.job.id)

    async def _worker_loop(self, runner: Runner) -> None:
        me = asyncio.current_task()
        assert me is not None
        while True:
            handle = await self.next_job()
            handle.task = asyncio.create_task(runner.run(handle), name=f"job-{handle.job.id[:8]}")
            try:
                await handle.task
            except asyncio.CancelledError:
                if me.cancelling():
                    raise  # this WORKER is being shut down
                # otherwise only the job was cancelled (user /cancel): keep serving the queue
            except Exception:
                log.exception("job runner crashed", extra={"fields": {"job_id": handle.job.id}})
            finally:
                self.finish(handle, advance=not me.cancelling())
            if me.cancelling():
                # A runner may swallow the cancellation it was handed (user-cancel racing with
                # shutdown). Without this check the loop would block on the queue and stop() hang.
                raise asyncio.CancelledError

    def start(self, runner: Runner) -> None:
        for i in range(self._max_concurrent):
            self._workers.append(asyncio.create_task(self._worker_loop(runner), name=f"worker-{i}"))

    async def stop(self) -> list[JobHandle]:
        """Cancel workers (running jobs are interrupted) and mark still-waiting jobs interrupted."""
        for w in self._workers:
            w.cancel()
        for w in self._workers:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await w
        self._workers.clear()
        leftover = list(self._waiting.values())
        for handle in leftover:
            with contextlib.suppress(IllegalTransitionError, KeyError):
                self._db.transition(handle.job.id, JobState.INTERRUPTED, error_code="INTERRUPTED")
        self._waiting.clear()
        return leftover
