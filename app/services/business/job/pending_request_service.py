from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from app.abstractions.execution_queue import ExecutionQueueLoad, ExecutionQueueProtocol
from app.abstractions.job_executor import JobInputOwnerProtocol
from app.domain.itemized.execution_queue import (
    ComposerPendingRecord,
    QueueWithdrawal,
)
from app.schemas.internal_v2.pending_request import (
    PendingModelWaitDTO,
    PendingRequestListDTO,
    PendingRequestSummaryListDTO,
)
from app.services.business.job.pending_queue import JobPendingQueue
from app.services.business.job.pending_request_controller import (
    JobPendingRequestController,
    PendingJob,
)


class JobPendingRequestService:
    """协调内存待处理投影与持久 Thread 执行队列。"""

    def __init__(
        self,
        *,
        pending_queue: JobPendingQueue,
        lock: asyncio.Lock,
        execution_queue: ExecutionQueueProtocol | None,
        get_jobs: Callable[[], dict[str, PendingJob]],
        get_current_jobs: Callable[[], dict[tuple[str, str], str]],
        persist_terminal_status: Callable[[PendingJob, str], Awaitable[bool]],
        input_owner: JobInputOwnerProtocol | None,
        guard: Callable[[str, str], None] | None,
    ) -> None:
        self._execution_queue = execution_queue
        self._pending_queue = pending_queue
        self._head_waits: dict[tuple[str, str], tuple[str, str, PendingModelWaitDTO | None]] = {}
        self._controller = JobPendingRequestController(
            pending_queue=pending_queue,
            lock=lock,
            get_jobs=get_jobs,
            get_current_jobs=get_current_jobs,
            persist_terminal_status=persist_terminal_status,
            input_owner=input_owner, execution_queue=execution_queue,
            guard=guard,
        )

    async def load(self, session_id: str) -> ExecutionQueueLoad:
        return await self.execution_queue.load(session_id)

    async def unpaused_composer_inputs(self) -> tuple[ComposerPendingRecord, ...]:
        if self._execution_queue is None:
            return ()
        return await self._execution_queue.unpaused_composer_inputs()

    async def list(
        self, session_id: str, *, thread_id: str | None = None, after_commit: int | None = None,
        expected_revision: int | None = None,
    ) -> PendingRequestListDTO:
        snapshot = await self._controller.list(session_id, thread_id=thread_id, after_commit=after_commit, expected_revision=expected_revision)
        if thread_id is None and snapshot.snapshot_version > self._pending_queue.snapshot_version(session_id):
            self._pending_queue.set_snapshot_version(session_id, snapshot.snapshot_version)
        if not self._head_waits:
            return snapshot
        requests = []
        for request in snapshot.requests:
            head = self._head_waits.get((request.session_id, request.thread_id))
            if head is not None and head[0] == request.message_id and (request.waiting_reason is None or head[2] is not None):
                request = request.model_copy(update={"waiting_reason": head[1], "model_wait": head[2]})
            requests.append(request)
        return snapshot.model_copy(update={"requests": requests})

    def set_head_wait(
        self, session_id: str, thread_id: str, message_id: str, reason: str, model_wait: PendingModelWaitDTO | None,
    ) -> bool:
        key = (session_id, thread_id)
        waiting = (message_id, reason, model_wait)
        if self._head_waits.get(key) == waiting:
            return False
        self._head_waits[key] = waiting
        return True

    def clear_head_wait(self, session_id: str, thread_id: str | None) -> None:
        if thread_id is not None:
            self._head_waits.pop((session_id, thread_id), None)
            return
        for key in tuple(self._head_waits):
            if key[0] == session_id:
                del self._head_waits[key]

    async def list_summaries(
        self,
        session_id: str,
        *,
        limit: int,
        thread_id: str,
    ) -> PendingRequestSummaryListDTO:
        if self._execution_queue is None:
            return await self._controller.list_summaries(session_id, limit=limit, thread_id=thread_id)
        return await self._execution_queue.load_summaries(session_id, limit=limit, thread_id=thread_id)

    async def remove(self, session_id: str, message_id: str) -> str:
        return await self._controller.remove(session_id, message_id)

    async def withdraw(
        self, session_id: str, thread_id: str, message_ids: tuple[str, ...], *, for_edit: bool = False,
    ) -> QueueWithdrawal:
        return await self._controller.withdraw(session_id, thread_id, message_ids, for_edit=for_edit)

    @property
    def execution_queue(self) -> ExecutionQueueProtocol:
        if self._execution_queue is None:
            raise RuntimeError("Job 调度缺少持久 Thread 执行队列 owner")
        return self._execution_queue

    async def refresh_version(self, session_id: str) -> None:
        if self._execution_queue is not None:
            version = await self._execution_queue.snapshot_version(session_id)
            self._pending_queue.set_snapshot_version(session_id, version)
