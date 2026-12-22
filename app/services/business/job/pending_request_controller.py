from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Protocol

from app.abstractions.execution_queue import ExecutionQueueProtocol
from app.abstractions.job_executor import JobInputOwnerProtocol
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import (
    ExecutionBinding,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import (
    ComposerDelivery,
    ComposerPendingRecord,
    ExecutionQueueSnapshot,
    QueueWithdrawalOutcome,
)
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.message import AttachmentRef
from app.schemas.internal_v2.pending_request import (
    PendingRequestControl,
    PendingRequestDTO,
    PendingRequestListDTO,
    PendingRequestSummaryDTO,
    PendingRequestSummaryListDTO,
    QueueDispatchPolicy,
)
from app.services.business.job.lifecycle import transition_job_status
from app.services.business.job.pending_queue import JobPendingQueue
from app.services.business.message_display import project_message_for_display


class PendingJob(Protocol):
    job_id: str
    execution_binding: ExecutionBinding
    message_id: str
    session_id: str
    thread_id: str
    message: str
    agent_id: str
    gateway_id: str | None
    request_id: str | None
    message_created_at: str
    message_metadata: dict[str, object]
    attachments: list[AttachmentRef]
    queue_dispatch_policy: QueueDispatchPolicy | None
    status: JobStatus
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    ended_at: datetime | None


class JobPendingRequestController:
    """实现待处理消息的查询和控制，不负责模型执行。"""

    def __init__(
        self,
        *,
        pending_queue: JobPendingQueue,
        lock: asyncio.Lock,
        get_jobs: Callable[[], dict[str, PendingJob]],
        get_current_jobs: Callable[[], dict[tuple[str, str], str]],
        persist_terminal_status: Callable[[PendingJob, str], Awaitable[bool]],
        input_owner: JobInputOwnerProtocol | None,
        execution_queue: ExecutionQueueProtocol | None,
        guard: Callable[[str, str], None] | None,
    ) -> None:
        self._pending_queue = pending_queue
        self._lock = lock
        self._get_jobs = get_jobs
        self._get_current_jobs = get_current_jobs
        self._persist_terminal_status = persist_terminal_status
        self._input_owner = input_owner
        self._execution_queue = execution_queue
        self._guard = guard

    def _job_by_message_id(self, session_id: str, message_id: str) -> PendingJob:
        jobs = self._get_jobs()
        for job_id in self._pending_queue.queued_job_ids(session_id):
            job = jobs.get(job_id)
            if job is not None and job.message_id == message_id:
                return job
        raise ValueError(f"Session {session_id} 中不存在待处理消息 {message_id}")

    async def _dto(self, job: PendingJob, position: int) -> PendingRequestDTO:
        entry = self._pending_queue.entry(job.job_id)
        if job.queue_dispatch_policy is None:
            raise RuntimeError(f"待处理 Job 缺少 queue_dispatch_policy: job_id={job.job_id}")
        execution_binding = job.execution_binding
        if isinstance(execution_binding, TurnExecutionIdentity):
            turn_id = execution_binding.turn_id
        elif isinstance(execution_binding, InternalExecutionIntent):
            turn_id = None
        else:
            raise TypeError("待处理 Job execution_binding 类型非法")
        reference = PendingRequestControl(
            job_id=job.job_id,
            execution_binding=execution_binding,
            message_id=job.message_id,
            session_id=job.session_id,
            thread_id=job.thread_id,
            turn_id=turn_id,
            queue_dispatch_policy=entry.queue_dispatch_policy,
            enqueue_sequence=entry.enqueue_sequence,
            position=position,
            status="queued",
            waiting_reason=entry.waiting_reason,
            last_dispatch_boundary=entry.last_dispatch_boundary,
            agent_id=job.agent_id,
            gateway_id=job.gateway_id,
            request_id=job.request_id,
            created_at=job.created_at,
            updated_at=job.updated_at,
            snapshot_version=self._pending_queue.snapshot_version(job.session_id),
        )
        content, attachments = job.message, job.attachments
        created_at, metadata = job.message_created_at, job.message_metadata
        if self._input_owner is not None:
            message = await run_sync_shielded(self._input_owner.accepted_job_message, reference)
            content, attachments = message.content, message.attachments
            created_at = message.created_at.isoformat()
            metadata = {**message.metadata, "backyard_model_plan_id": job.message_metadata.get("backyard_model_plan_id")}
        display = project_message_for_display(content, metadata)
        return PendingRequestDTO(
            **reference.model_dump(), content=display.content, attachments=list(attachments) if display.visible else [],
            message_created_at=created_at, message_metadata=display.metadata,
        )

    def _active_job_id(self, session_id: str, thread_id: str | None) -> str | None:
        current_jobs = self._get_current_jobs()
        if thread_id is not None:
            return current_jobs.get((session_id, thread_id))
        return next((value for key, value in current_jobs.items() if key[0] == session_id), None)

    async def list(
        self, session_id: str, *, thread_id: str | None = None, selected: ExecutionQueueSnapshot | None = None,
    ) -> PendingRequestListDTO:
        if self._execution_queue is not None:
            # 先读取权威顺序和 CAS 版本，再短暂读取本地等待原因。
            snapshot = await self._execution_queue.snapshot(session_id, thread_id, selected=selected)
            async with self._lock:
                entries = {job_id: self._pending_queue.entry(job_id)
                           for job_id in self._pending_queue.queued_job_ids(session_id, thread_id)}
                return snapshot.model_copy(update={"requests": [request.model_copy(update={
                    "waiting_reason": entries[request.job_id].waiting_reason,
                    "last_dispatch_boundary": entries[request.job_id].last_dispatch_boundary,
                }) if request.job_id in entries else request for request in snapshot.requests]})
        async with self._lock:
            return await self._snapshot_unlocked(session_id, thread_id=thread_id)

    async def list_summaries(
        self,
        session_id: str,
        *,
        limit: int,
        thread_id: str | None = None,
    ) -> PendingRequestSummaryListDTO:
        async with self._lock:
            jobs = self._get_jobs()
            job_ids = self._pending_queue.queued_job_ids(session_id, thread_id)
            summaries = []
            for job_id in job_ids[:limit]:
                job = jobs.get(job_id)
                if job is None:
                    raise RuntimeError(
                        f"FIFO 队列引用不存在的 Job: session_id={session_id}, job_id={job_id}"
                    )
                entry = self._pending_queue.entry(job_id)
                summaries.append(
                    PendingRequestSummaryDTO(
                        job_id=job.job_id,
                        message_id=job.message_id,
                        thread_id=job.thread_id,
                        enqueue_sequence=entry.enqueue_sequence,
                        queue_dispatch_policy=entry.queue_dispatch_policy,
                        status="queued",
                        updated_at=job.updated_at,
                    )
                )
            return PendingRequestSummaryListDTO(
                session_id=session_id,
                thread_id=thread_id,
                active_job_id=self._active_job_id(session_id, thread_id),
                requests=summaries,
                request_count=len(job_ids),
                snapshot_version=self._pending_queue.snapshot_version(session_id),
                truncated=len(summaries) < len(job_ids),
            )

    async def _snapshot_unlocked(
        self, session_id: str, *, thread_id: str | None = None,
    ) -> PendingRequestListDTO:
        jobs = self._get_jobs()
        requests = []
        for position, job_id in enumerate(
            self._pending_queue.queued_job_ids(session_id, thread_id)
        ):
            job = jobs.get(job_id)
            if job is None:
                raise RuntimeError(
                    f"FIFO 队列引用不存在的 Job: session_id={session_id}, job_id={job_id}"
                )
            requests.append(await self._dto(job, position))
        return PendingRequestListDTO(
            session_id=session_id,
            thread_id=thread_id,
            active_job_id=self._active_job_id(session_id, thread_id),
            requests=requests,
            snapshot_version=self._pending_queue.snapshot_version(session_id),
        )

    async def update_policy(
        self,
        session_id: str,
        message_id: str,
        *,
        queue_dispatch_policy: ComposerDelivery,
        thread_id: str,
        expected_thread_revision: int,
    ) -> str:
        async with self._lock:
            if self._execution_queue is None:
                raise RuntimeError("待处理消息控制缺少持久执行队列 owner")
            if self._guard is not None:
                self._guard(session_id, thread_id)
            entry = next((entry for entry in (await self._execution_queue.load(session_id)).entries
                          if isinstance(entry, ComposerPendingRecord) and entry.message_id == message_id
                          and entry.thread_id == thread_id), None)
            if entry is not None:
                await self._execution_queue.update_composer_delivery(
                    entry, queue_dispatch_policy, expected_revision=expected_thread_revision,
                )
                return thread_id
            job = self._job_by_message_id(session_id, message_id)
            if job.thread_id != thread_id:
                raise ValueError("待处理消息不属于目标 Thread")
            if queue_dispatch_policy == "supplement":
                raise ValueError("已绑定独立执行的待发项不能改为补充")
            await self._execution_queue.update_policy(
                session_id, thread_id, job.job_id, queue_dispatch_policy,
                expected_thread_revision=expected_thread_revision,
            )
            self._pending_queue.set_snapshot_version(session_id, await self._execution_queue.snapshot_version(session_id))
            self._pending_queue.update_policy(session_id, job.job_id, queue_dispatch_policy)
            job.queue_dispatch_policy = queue_dispatch_policy
            job.updated_at = datetime.now()  # noqa: DTZ005
        return job.thread_id

    async def remove(self, session_id: str, message_id: str) -> str:
        async with self._lock:
            if self._execution_queue is not None:
                entry = next((entry for entry in (await self._execution_queue.load(session_id)).entries
                              if isinstance(entry, ComposerPendingRecord) and entry.message_id == message_id), None)
                if entry is not None:
                    if self._guard is not None:
                        self._guard(session_id, entry.thread_id)
                    await self._execution_queue.withdraw_composer(entry)
                    return entry.thread_id
            job = self._job_by_message_id(session_id, message_id)
            if self._guard is not None:
                self._guard(session_id, job.thread_id)
            await self._withdraw_job(job)
        return job.thread_id

    async def _withdraw_job(self, job: PendingJob) -> None:
        await self._persist_terminal_status(job, "cancelled")
        self._pending_queue.remove(job.session_id, job.job_id)
        transition_job_status(job, JobStatus.cancelled, error_message="消息已从队列撤回")

    async def withdraw(
        self, session_id: str, thread_id: str, message_ids: tuple[str, ...], *, for_edit: bool = False,
    ) -> dict[str, QueueWithdrawalOutcome]:
        async with self._lock:
            if self._guard is not None:
                self._guard(session_id, thread_id)
            if for_edit:
                if self._execution_queue is None or len(message_ids) != 1:
                    raise RuntimeError("取回编辑需要一个原生排队输入")
                message_id = message_ids[0]
                snapshot = await self._execution_queue.snapshot(session_id, thread_id)
                target = next((item for item in snapshot.requests if item.message_id == message_id), None)
                if target is None or target.operation_id is None or target.job_id is not None or target.task_trigger:
                    raise RuntimeError("消息已不在可编辑的排队状态")
                if target.attachments:
                    if self._input_owner is None:
                        raise RuntimeError("取回编辑缺少消息附件校验入口")
                    try:
                        await run_sync_shielded(self._input_owner.verify_attachment_references, target.attachments)
                    except (OSError, ValueError, RuntimeError) as error:
                        raise RuntimeError(f"附件无法取回，消息留在原队列：{error}") from error
            outcomes = await self._execution_queue.withdraw_composer_inputs(
                session_id, thread_id, message_ids,
            ) if self._execution_queue is not None else {}
            if for_edit:
                return {message_id: outcomes.get(message_id, "not_pending")}
            remaining = set(message_ids).difference(outcomes)
            if remaining:
                jobs_by_id = self._get_jobs()
                queued = self._pending_queue.queued_job_ids(session_id, thread_id)
                for job_id in queued:
                    job = jobs_by_id[job_id]
                    if job.message_id in remaining and isinstance(job.execution_binding, TurnExecutionIdentity):
                        await self._withdraw_job(job)
                        outcomes[job.message_id] = "withdrawn"
            return {message_id: outcomes.get(message_id, "not_pending") for message_id in message_ids}
