from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from typing import Literal, Protocol

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.execution_pause import ExecutionPause
from app.core.session_interrupt_state import JobInterrupt
from app.domain.itemized.execution_queue import (
    ExecutionQueuePause,
    ExecutionQueueRecord,
)
from app.schemas.internal_v2.common import ControlAction, JobStatus
from app.schemas.internal_v2.execution_control import ThreadExecutionControlDTO
from app.schemas.internal_v2.job import JobControlRequest, JobControlResponseDTO
from app.schemas.internal_v2.pending_request import PendingRequestListDTO
from app.services.business.job.lifecycle import (
    ACTIVE_JOB_STATUSES,
    PAUSABLE_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    transition_job_status,
)
from app.services.business.job.pending_queue import JobPendingQueue
from app.services.business.job.pending_request_controller import PendingJob
from app.services.business.job.pending_request_service import JobPendingRequestService
from app.services.infrastructure.events.event_channel_service import (
    EventChannel,
    EventChannelService,
    EventChannelSpec,
    channel_name,
)

ThreadControlFrame = ThreadExecutionControlDTO | PendingRequestListDTO
ThreadControlSnapshot = tuple[ThreadExecutionControlDTO, PendingRequestListDTO]


@dataclass
class _ThreadControlObservation:
    channel: EventChannel[ThreadControlSnapshot | Exception]
    changed: asyncio.Event
    task: asyncio.Task[None] | None = None


@dataclass(frozen=True, slots=True)
class _ThreadPause:
    pause_id: str
    gate: ExecutionPause


class JobControlTarget(PendingJob, Protocol):
    task: asyncio.Task | None
    execution_pause: ExecutionPause
    queue_record: ExecutionQueueRecord | None
    user_interrupt: JobInterrupt


class JobControlValueError(ValueError):
    pass


class JobControlRuntimeError(RuntimeError):
    pass


class JobControlService:
    """精确 Thread 暂停推进，Job 取消仍由原终态 owner 结算。"""

    def __init__(
        self, *, get_jobs: Callable[[], Mapping[str, JobControlTarget]],
        get_current_jobs: Callable[[], Mapping[tuple[str, str], str]],
        pending_queue: JobPendingQueue, pending_requests: JobPendingRequestService,
        dispatch_lock: asyncio.Lock,
        schedule_after_resume: Callable[[str, str], Awaitable[None]],
        schedule_after_cancel: Callable[[JobControlTarget], Awaitable[None]],
        persist_terminal_status: Callable[[PendingJob, str], Awaitable[bool]],
    ) -> None:
        self._get_jobs = get_jobs
        self._get_current_jobs = get_current_jobs
        self._pending_queue = pending_queue
        self._pending_requests = pending_requests
        self._dispatch_lock = dispatch_lock
        self._schedule_after_resume = schedule_after_resume
        self._schedule_after_cancel = schedule_after_cancel
        self._persist_terminal_status = persist_terminal_status
        # 只持有尚未恢复的 Thread 门；不复制队列、执行结果或任务生命周期。
        self._paused_threads: dict[tuple[str, str], _ThreadPause] = {}
        self._channels = EventChannelService()
        self._observations: dict[tuple[str, str], _ThreadControlObservation] = {}

    def notify_changed(self, session_id: str, thread_id: str) -> None:
        if observation := self._observations.get((session_id, thread_id)):
            observation.changed.set()

    def notify_from_writer(self, session_id: str, thread_id: str) -> None:
        # 封存可能在写线程完成。只唤醒此次提交时仍在观察的任务。
        observation = self._observations.get((session_id, thread_id))
        if observation is not None and observation.task is not None:
            observation.task.get_loop().call_soon_threadsafe(observation.changed.set)

    async def changes(
        self, session_id: str, thread_id: str, *,
        admit: Callable[[], AbstractAsyncContextManager[None]],
    ) -> AsyncIterator[ThreadControlFrame]:
        key = (session_id, thread_id)
        observation = self._observations.get(key)
        if observation is None:
            channel = self._channels.ensure_channel(EventChannelSpec(
                name=channel_name("job.control", f"{session_id}:{thread_id}"), max_queue_size=1, history_size=1,
            ))
            observation = _ThreadControlObservation(channel, asyncio.Event())
            observation.task = asyncio.create_task(
                self._project_changes(observation, session_id, thread_id, admit),
            )
            self._observations[key] = observation
        subscription = observation.channel.subscribe(label="thread-execution-control")
        try:
            sequence = 0
            previous_control = previous_queue = None
            # 同一份最新快照可以覆盖积压。
            while True:
                current = observation.channel.replay(after_sequence=sequence, limit=1)
                if not current:
                    await subscription.next()
                    continue
                delivery = current[0]
                sequence = delivery.sequence
                if isinstance(delivery.event, Exception):
                    raise delivery.event
                control, pending = delivery.event
                if control != previous_control:
                    yield control
                    previous_control = control
                if pending != previous_queue:
                    yield pending
                    previous_queue = pending
        finally:
            observation.channel.unsubscribe(subscription)
            if not observation.channel.subscriber_ids:
                del self._observations[key]
                self._channels.remove_channel_if_unused(observation.channel.name)
                if observation.task is not None:
                    observation.task.cancel()
                    await asyncio.gather(observation.task, return_exceptions=True)

    async def _project_changes(
        self, observation: _ThreadControlObservation, session_id: str, thread_id: str,
        admit: Callable[[], AbstractAsyncContextManager[None]],
    ) -> None:
        try:
            while True:
                observation.changed.clear()
                async with admit():
                    snapshot = await self.snapshot(session_id, thread_id)
                    pending = await self._pending_requests.list(session_id, thread_id=thread_id)
                observation.channel.publish((snapshot, pending))
                job = self._current(session_id, thread_id)
                paused = self._paused_threads.get((session_id, thread_id))
                gate = paused.gate if paused else job.execution_pause if job else None
                if gate is None:
                    await observation.changed.wait()
                    continue
                notification = asyncio.create_task(observation.changed.wait())
                in_flight = None
                if snapshot.tools_in_flight is not None:
                    in_flight = snapshot.tools_in_flight + int(bool(snapshot.model_in_flight))
                pause = asyncio.create_task(gate.wait_state_change(snapshot.state, in_flight=in_flight))
                tasks = [notification, pause]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except Exception as error:  # noqa: BLE001 — 观察失败由原请求入口交付，不得静默挂起。
            observation.channel.publish(error)

    def advancement_paused(self, session_id: str, thread_id: str) -> bool:
        return (session_id, thread_id) in self._paused_threads

    def paused_threads(self, session_id: str, thread_id: str | None) -> set[str]:
        return {key[1] for key in self._paused_threads if key[0] == session_id and (thread_id is None or key[1] == thread_id)}

    def _current(self, session_id: str, thread_id: str) -> JobControlTarget | None:
        job_id = self._get_current_jobs().get((session_id, thread_id))
        job = self._get_jobs().get(job_id) if job_id else None
        return job if job is not None and job.status not in TERMINAL_JOB_STATUSES else None

    def restore_pauses(self, pauses: tuple[ExecutionQueuePause, ...]) -> None:
        for pause in pauses:
            self._bind_pause(pause, None)

    def _bind_pause(self, pause: ExecutionQueuePause, job: JobControlTarget | None) -> None:
        key = (pause.session_id, pause.thread_id)
        existing = self._paused_threads.get(key)
        if existing is not None:
            if existing.pause_id != pause.pause_id:
                raise JobControlRuntimeError("Thread 暂停门与持久化暂停身份不一致")
            return
        gate = job.execution_pause if job else ExecutionPause()
        self._paused_threads[key] = _ThreadPause(pause.pause_id, gate)
        gate.request()

    async def _read_control(
        self, session_id: str, thread_id: str,
    ) -> tuple[ThreadExecutionControlDTO, ExecutionQueuePause | None]:
        job = self._current(session_id, thread_id)
        paused = self._paused_threads.get((session_id, thread_id))
        # 活动执行与暂停身份已在调度锁内绑定。执行离开后才需要从原队列核对是否失联。
        pause = None
        if paused and job is None:
            pause = await self._pending_requests.execution_queue.pause_state(session_id, thread_id)
            if pause is None or pause.pause_id != paused.pause_id:
                raise JobControlRuntimeError("Thread 暂停门与持久化暂停身份不一致")
        if job is not None and job.queue_record is None:
            raise JobControlRuntimeError(f"当前 Job 缺少权威 execution admission: {job.job_id}")
        gate = job.execution_pause if job is not None else None
        draining = gate is not None and gate.state == "pausing"
        return ThreadExecutionControlDTO(
            session_id=session_id, thread_id=thread_id,
            job_id=job.job_id if job else None,
            model_in_flight=bool(gate.active_models) if draining else None,
            tools_in_flight=gate.active_count - gate.active_models if draining else None,
            paused_at=gate.paused_at if gate else None,
            paused_duration_ms=gate.paused_duration_ms if gate else None,
            turn_id=job.queue_record.cursor.admission.turn_id if job else None,
            composer_operation_id=job.queue_record.composer_operation_id if job else None,
            execution_id=(job.queue_record.cursor.admission.execution_id if job else
                          pause.execution_id if pause is not None and pause.outcome == "execution_lost" else None),
            state=paused.gate.state if paused else "running" if job else "idle",
            advancement_paused=paused is not None,
            can_resume=paused is not None,
            pause_id=paused.pause_id if paused else None,
        ), pause

    async def snapshot(self, session_id: str, thread_id: str) -> ThreadExecutionControlDTO:
        async with self._dispatch_lock:
            snapshot, _ = await self._read_control(session_id, thread_id)
            return snapshot

    async def change_advancement(
        self, session_id: str, thread_id: str, *, action: Literal["pause", "resume"],
        expected_execution_id: str | None, expected_pause_id: str | None, operation_id: str | None,
        admit: Callable[[], AbstractAsyncContextManager[None]],
        resume_execution: Callable[[ExecutionQueuePause], Awaitable[str]] | None = None,
    ) -> ThreadExecutionControlDTO | None:
        """暂停返回提交快照，继续由调用方退出输入准入后调度并读取快照。"""
        async with admit(), self._dispatch_lock:
            job = self._current(session_id, thread_id)
            if action == "pause":
                pausable_job = job if job is not None and job.status in PAUSABLE_JOB_STATUSES else None
                await self._change_gate(session_id, thread_id, action=action, job=pausable_job, operation_id=operation_id)
                snapshot, _ = await self._read_control(session_id, thread_id)
                return snapshot
            observed, pause = await self._read_control(session_id, thread_id)
            if observed.execution_id != expected_execution_id:
                raise JobControlValueError("执行已变化，请刷新控制状态后重试")
            if observed.pause_id is None:
                raise JobControlValueError("当前 Thread 没有可继续的暂停")
            if observed.pause_id != expected_pause_id:
                raise JobControlValueError("Thread 暂停意图已变化，请刷新控制状态后重试")
        continuation_job_id = None
        if pause is not None and pause.outcome == "execution_lost":
            if resume_execution is None:
                raise JobControlRuntimeError("跨进程继续缺少内部执行准入 owner")
            # 不持调度锁进入消息准入；持久暂停门在新输入接受完成前保持关闭。
            continuation_job_id = await resume_execution(pause)
        async with admit(), self._dispatch_lock:
            await self._change_gate(session_id, thread_id, action="resume", job=job,
                                    pause_id=observed.pause_id, continuation_job_id=continuation_job_id)
        return None

    async def _change_gate(
        self, session_id: str, thread_id: str, *, action: Literal["pause", "resume"],
        job: JobControlTarget | None, pause_id: str | None = None,
        continuation_job_id: str | None = None, operation_id: str | None = None,
    ) -> None:
        async def commit() -> None:
            key = (session_id, thread_id)
            if action == "pause":
                if job is not None and job.status not in PAUSABLE_JOB_STATUSES:
                    raise JobControlValueError(f"当前 Job 状态不能暂停: {job.status.value}")
                if key in self._paused_threads and operation_id is None:
                    return
                if job is not None and job.queue_record is None:
                    raise JobControlRuntimeError(f"当前 Job 缺少权威 execution admission: {job.job_id}")
                execution_id = job.queue_record.cursor.admission.execution_id if job else None
                pause = await self._pending_requests.execution_queue.pause(
                    session_id, thread_id, execution_id=execution_id, operation_id=operation_id,
                )
                if pause is None:
                    return
                self._bind_pause(pause, job)
            else:
                pause = await self._pending_requests.execution_queue.pause_state(session_id, thread_id)
                if pause is None or pause_id is not None and pause.pause_id != pause_id:
                    raise JobControlValueError("Thread 暂停意图已变化，请刷新控制状态后重试")
                await self._pending_requests.execution_queue.resume(
                    session_id, thread_id, pause_id=pause.pause_id, continuation_job_id=continuation_job_id,
                )
                self._paused_threads.pop(key).gate.resume()
            self.notify_changed(session_id, thread_id)
        # 提交与内存发布必须一起结算；请求取消不能留下已落盘但仍推进的运行时。
        await run_cleanup_shielded(commit)

    def retire_deleted_thread(self, session_id: str, thread_id: str) -> None:
        """旧 Job 和队列已结清。持久暂停随历史删除，不再唤醒原执行或派发后继。"""
        self._paused_threads.pop((session_id, thread_id), None)

    async def clear_advancement(self, session_id: str, thread_id: str | None) -> None:
        """停止策略要求继续或丢弃队列时释放暂停门；调用方持有调度锁。"""
        for key in tuple(self._paused_threads):
            if key[0] == session_id and (thread_id is None or key[1] == thread_id):
                await self._change_gate(*key, action="resume", job=None)

    async def pause_pending_thread(
        self, session_id: str, thread_id: str, *, expected_head: str | None = None,
        completed_execution_id: str | None = None,
    ) -> None:
        """调用方持调度锁。准备失败仅暂停原队首，停止后保留队列则解除旧执行绑定。"""
        async def commit() -> None:
            pause = await self._pending_requests.execution_queue.pause(
                session_id, thread_id, execution_id=None, expected_head=expected_head,
                completed_execution_id=completed_execution_id,
            )
            if pause is None:
                if expected_head is not None:
                    return
                raise JobControlRuntimeError("停止后保留队列未取得暂停身份")
            self._pending_requests.clear_head_wait(session_id, thread_id)
            self._bind_pause(pause, None)
            self.notify_changed(session_id, thread_id)
        await run_cleanup_shielded(commit)

    async def control(self, job_id: str, control_request: JobControlRequest, *,
                      interrupt_request_id: str | None = None,
                      admission: AbstractAsyncContextManager[None] | None = None) -> JobControlResponseDTO:
        action = control_request.action
        if action not in {ControlAction.pause, ControlAction.resume, ControlAction.cancel}:
            raise JobControlValueError(f"Job 控制动作尚未实现: {action.value}")
        task_to_cancel: asyncio.Task | None = None
        job_to_finalize: JobControlTarget | None = None
        pending_session_id: str | None = None
        pause_id: str | None = None
        async with admission or nullcontext(), self._dispatch_lock:
            job = self._get_jobs().get(job_id)
            if job is None:
                raise JobControlValueError(f"Job {job_id} not found")
            if interrupt_request_id is not None:
                if action != ControlAction.cancel or job.user_interrupt.request_id != interrupt_request_id:
                    raise JobControlValueError("用户中断身份与原 Job 已接受的请求不一致")
                if job.status in TERMINAL_JOB_STATUSES:
                    return JobControlResponseDTO(
                        job_id=job_id, session_id=job.session_id, thread_id=job.thread_id,
                        status=job.status, control_state=job.execution_pause.state,
                    )
            if action in {ControlAction.pause, ControlAction.resume}:
                if job.status in TERMINAL_JOB_STATUSES:
                    raise JobControlValueError(f"终态 Job 不能暂停或继续: job_id={job_id} status={job.status.value}")
                if job.task is None or job.task.done():
                    raise JobControlRuntimeError(f"Job 没有可暂停的执行任务: job_id={job_id} status={job.status.value}")
                if self._current(job.session_id, job.thread_id) is not job:
                    raise JobControlValueError("Job 已不再是当前执行")
                if action == ControlAction.resume and not control_request.expected_pause_id:
                    raise JobControlValueError("继续 Job 必须指定原暂停身份")
                await self._change_gate(
                    job.session_id, job.thread_id, action="pause" if action == ControlAction.pause else "resume",
                    job=job, pause_id=control_request.expected_pause_id,
                )
                if action == ControlAction.pause:
                    pause_id = self._paused_threads[job.session_id, job.thread_id].pause_id
            elif job.status in {JobStatus.accepted, JobStatus.queued}:
                await self._persist_terminal_status(job, "cancelled")
                if job.status == JobStatus.queued:
                    self._pending_queue.remove(job.session_id, job.job_id)
                transition_job_status(job, JobStatus.cancelled, error_message="任务被用户取消")
                pending_session_id = job.session_id
            elif job.status in ACTIVE_JOB_STATUSES | {JobStatus.paused, JobStatus.cancelling}:
                transition_job_status(job, JobStatus.cancelling)
                if job.task is not None and not job.task.done():
                    task_to_cancel = job.task
                else:
                    job_to_finalize = job
            else:
                raise JobControlValueError(f"终态 Job 不允许取消: job_id={job_id} status={job.status.value}")
        if task_to_cancel is not None:
            task_to_cancel.cancel()
        if job_to_finalize is not None:
            await self._schedule_after_cancel(job_to_finalize)
        if pending_session_id is not None:
            await self._pending_requests.refresh_version(pending_session_id)
        if action == ControlAction.resume:
            await self._schedule_after_resume(job.session_id, job.thread_id)
        return JobControlResponseDTO(
            job_id=job_id, session_id=job.session_id, thread_id=job.thread_id,
            status=job.status, control_state=job.execution_pause.state, pause_id=pause_id,
        )
