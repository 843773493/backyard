"""工作区执行的启动恢复、准入排空与强制停止编排。"""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from app.abstractions.execution_queue import ExecutionQueueProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.abstractions.turn_terminal_status import TurnTerminalStatusWriter
from app.agents.checkpoint_recovery import CheckpointRecoveryRejectedError
from app.core.failures import public_error
from app.core.identifier import create_prefixed_id
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import validate_workspace_id
from app.schemas.event import (
    SessionInterruptedEvent,
    SessionInterruptedPayload,
)
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.runtime import (
    RuntimeDrainBlockerDTO,
    RuntimeDrainResultDTO,
    RuntimeInfoDTO,
    RuntimeLifecycleState,
)
from app.services.business.job.service import JobService, JobState
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry


class WorkspaceRuntimeLifecycleService:
    """协调本工作区的 Job、后台任务及持久执行恢复；不管理 Backend 进程。"""

    def __init__(
        self,
        *,
        workspace_id: str,
        job_service: JobService,
        background_task_registry: BackgroundTaskRegistry,
        trace_event_store: TraceEventStore,
        message_stream_store: MessageStreamStore,
        terminal_status_writer: TurnTerminalStatusWriter | None = None,
        pending_tool_checkpoint_id: Callable[[JobState], Awaitable[str | None]],
        execution_queue_service: ExecutionQueueProtocol,
    ) -> None:
        self._workspace_id = validate_workspace_id(workspace_id)
        self._job_service = job_service
        self._background_task_registry = background_task_registry
        self._trace_event_store = trace_event_store
        self._message_stream_store = message_stream_store
        self._terminal_status_writer = terminal_status_writer
        self._pending_tool_checkpoint_id = pending_tool_checkpoint_id
        self._execution_queue_service = execution_queue_service
        self._lifecycle_state: RuntimeLifecycleState = "ready"
        self._start_time: float | None = None
        self._startup_reconciliation_errors: list[dict[str, str]] = []
        self._start_execution_on_resume = False
        self.on_admission_reopened: Callable[[], None] | None = None

    def hold_startup_execution(self) -> None:
        """允许挂载及读取验证，但保留启动恢复和原持久队列的调度门。"""
        self._job_service.close_admission()
        self._lifecycle_state = "draining"
        self._start_execution_on_resume = True

    @property
    def startup_reconciliation_errors(self) -> list[dict[str, str]]:
        """返回启动恢复被拒的检查点信息，供健康检查暴露。"""
        return list(self._startup_reconciliation_errors)

    async def status(self) -> RuntimeInfoDTO:
        if self._start_time is None:
            self._start_time = time.time()

        blockers = await self._blockers()
        return RuntimeInfoDTO(
            pid=os.getpid(),
            uptime_seconds=int(time.time() - self._start_time),
            workspace_id=self._workspace_id,
            active_jobs=sum(1 for blocker in blockers if blocker.kind == "job"),
            lifecycle_state=self._lifecycle_state,
            accepting_jobs=self._job_service.accepting_jobs,
            blockers=blockers,
            loaded_agents=["planner", "executor", "reviewer", "summarizer"],
        )

    async def begin_drain(self) -> RuntimeDrainResultDTO:
        if self._lifecycle_state == "stopping":
            raise ClientStateConflictError(
                "Workspace API 已进入 stopping，不能重新开始 drain"
            )
        self._job_service.close_admission()
        self._lifecycle_state = "draining"
        return await self._drain_result()

    async def cancel_drain(self) -> RuntimeDrainResultDTO:
        if self._lifecycle_state != "draining":
            raise ClientStateConflictError(
                f"只有 draining 状态可以取消排空，当前状态: {self._lifecycle_state}"
            )
        self._job_service.open_admission()
        if self._start_execution_on_resume:
            await self._job_service.start_restored_executions()
            self._start_execution_on_resume = False
        self._lifecycle_state = "ready"
        if self.on_admission_reopened is not None:
            self.on_admission_reopened()
        return await self._drain_result()

    async def force_interrupt(self) -> RuntimeDrainResultDTO:
        if self._lifecycle_state != "draining":
            raise ClientStateConflictError(
                f"强制中断前必须先进入 draining，当前状态: {self._lifecycle_state}"
            )
        reason = "Gateway 显式强制重启 Workspace API"
        interrupted_jobs = await self._job_service.force_interrupt_active(reason=reason)
        interrupted_background = (
            await self._background_task_registry.cancel_all_active(reason=reason)
        )
        self._lifecycle_state = "stopping"
        result = await self._drain_result()
        result.interrupted_resources = interrupted_jobs + interrupted_background
        return result

    def _read_trace_job_owners(self) -> dict[str, tuple[str, str]]:
        """完整校验历史，只保留恢复需要的 Job 归属，不驻留事件正文。"""
        terminal_types = {
            "job_completed",
            "job_cancelled",
            "job_failed",
            "session_interrupted",
        }
        job_owners: dict[str, tuple[str, str]] = {}
        lifecycle_jobs_by_session: dict[str, set[str]] = {}
        for session_id in self._trace_event_store.list_session_ids():
            lifecycle_jobs: set[str] = set()
            owner_error: RuntimeError | None = None
            for event in self._trace_event_store.iter_events(session_id):
                if event.type in {"job_created", "job_started"} and owner_error is None:
                    owner = (event.payload.session_id, event.payload.thread_id)
                    phase = event.type.removeprefix("job_")
                    if owner[0] != session_id:
                        owner_error = RuntimeError(
                            f"Job {phase} owner 与 Trace 会话冲突: job_id={event.job_id!r}, "
                            f"trace_session={session_id!r}, owner={owner!r}"
                        )
                    else:
                        previous = job_owners.setdefault(event.job_id, owner)
                        if previous != owner:
                            owner_error = RuntimeError(
                                f"同一 Job 的 {phase} owner 漂移: job_id={event.job_id!r}, "
                                f"previous={previous!r}, current={owner!r}"
                            )
                if event.type == "job_started" or event.type in terminal_types:
                    lifecycle_jobs.add(event.job_id)
            lifecycle_jobs_by_session[session_id] = lifecycle_jobs
            # 保留完整文件格式／协议错误优先于 owner 冲突的原归因顺序。
            if owner_error is not None:
                raise owner_error

        # 先校验全部 Trace 的 owner，再调用恢复端口或写入终态，避免跨会话冲突留下部分副作用。
        for session_id, lifecycle_jobs in lifecycle_jobs_by_session.items():
            for job_id in lifecycle_jobs:
                owner = job_owners.get(job_id)
                if owner is not None and owner[0] != session_id:
                    raise RuntimeError(
                        f"Job 终态 Trace 与 started owner 冲突: job_id={job_id!r}, "
                        f"trace_session={session_id!r}, owner={owner!r}"
                    )

        return job_owners

    async def reconcile_stale_executions(self) -> int:
        """保留首个 Provider 前的原 runtime 准入，恢复安全 checkpoint，其余执行标为丢失。"""
        self._startup_reconciliation_errors = []
        reconciled = 0
        resumed_job_ids: set[str] = set()
        job_owners = await run_sync_shielded(self._read_trace_job_owners)

        # 先恢复门，再装载任何队列或启动自动化；暂停意图不因原协程丢失而消失。
        self._job_service.restore_paused_threads(await self._execution_queue_service.pauses())

        records = await self._execution_queue_service.records()
        for record in records:
            admission = record.cursor.admission
            owner = (admission.session_id, admission.thread_id)
            traced_owner = job_owners.get(admission.job_id)
            if traced_owner is not None and traced_owner != owner:
                raise RuntimeError(f"执行队列与 Trace owner 冲突: job_id={admission.job_id}, queue={owner}, trace={traced_owner}")
        for record in records:
            admission = record.cursor.admission
            if self._terminal_status_writer is None:
                raise RuntimeError("启动恢复缺少 canonical terminal owner")
            committed = await run_sync_shielded(
                self._terminal_status_writer.execution_terminal_result, admission,
            )
            if committed is not None:
                # 原 convergence 的 execution 更新已由同事务 trigger 收尾队列。
                # 不重建 Job、不读取 checkpoint、不追加矛盾的失联 Trace。
                continue
            if record.phase == "queued":
                continue
            admission = record.cursor.admission
            claim = await self._execution_queue_service.claim(record)
            if claim is None:
                # 本地工作区没有备用 runtime 接管协议；不能跳过队首后宣告启动成功。
                raise RuntimeError(
                    "工作区执行仍由另一个 runtime 持有，拒绝并存启动: "
                    f"session_id={admission.session_id}, thread_id={admission.thread_id}, "
                    f"job_id={admission.job_id}；请先停止原 runtime 后重试"
                )
            restored = False
            try:
                request = await self._execution_queue_service.read_input(claim.record, position=0, snapshot_version=0)
                job = JobState(
                    job_id=admission.job_id, session_id=admission.session_id, thread_id=admission.thread_id,
                    message=request.content, message_id=request.message_id, message_created_at=request.message_created_at,
                    execution_binding=request.execution_binding, agent_id=request.agent_id,
                    status=JobStatus.running, message_metadata=dict(request.message_metadata), attachments=list(request.attachments),
                    gateway_id=request.gateway_id, request_id=request.request_id,
                    created_at=request.created_at, updated_at=request.updated_at, queue_dispatch_policy=request.queue_dispatch_policy,
                    queue_record=claim.record, queue_claim=claim,
                )
                paused = self._job_service.advancement_paused(admission.session_id, admission.thread_id)
                interrupt_id = await self._message_stream_store.requested_interrupt_id(admission)
                if admission.turn_id is None:
                    internal_interrupt = self._terminal_status_writer.internal_execution_interrupt(admission)
                    interrupt_id = None if internal_interrupt is None else internal_interrupt.interrupt_request_id
                interrupted = interrupt_id is not None
                if interrupted and paused:
                    pause = await self._execution_queue_service.pause_state(admission.session_id, admission.thread_id)
                    if pause is not None and pause.execution_id == admission.execution_id:
                        # 已接受打断时保留排队输入的暂停门，撤销对原执行的继续资格。
                        await self._execution_queue_service.pause(admission.session_id, admission.thread_id, execution_id=None)
                if interrupted or paused or not await self._execution_queue_service.before_dispatch(claim.record):
                    loss_message = "工作区后端重启，无法安全续接原 AgentLoop 执行"
                    failure = None
                    try:
                        if not interrupted and not paused:
                            job.resume_checkpoint_id = await self._pending_tool_checkpoint_id(job)
                    except CheckpointRecoveryRejectedError as error:
                        failure = public_error(error, code="execution_lost", stage="agent_execution")
                        loss_message = failure["message"]
                        self._startup_reconciliation_errors.append({
                            "session_id": job.session_id, "thread_id": job.thread_id, "job_id": job.job_id,
                            "error_type": type(error).__name__, "message": loss_message,
                        })
                    if job.resume_checkpoint_id is None:
                        if self._terminal_status_writer is None:
                            raise RuntimeError("无法安全恢复的执行缺少 canonical terminal owner")
                        await self._message_stream_store.reconcile_job_tools(
                            session_id=admission.session_id, thread_id=admission.thread_id, job_id=job.job_id,
                            terminal_status_writer=self._terminal_status_writer,
                        )
                        if not self._terminal_status_writer.mark_job_terminal_status(
                            session_id=admission.session_id, thread_id=admission.thread_id,
                            job_id=job.job_id, status="cancelled" if interrupted else "execution_lost", failure=failure,
                            interrupt_request_id=interrupt_id,
                        ):
                            raise RuntimeError("原持久执行缺少 terminal admission")
                        now = datetime.now(UTC)
                        await self._trace_event_store.append(admission.session_id, SessionInterruptedEvent(
                            event_id=create_prefixed_id("evt"), job_id=job.job_id, agent_id="runtime_reconciler", timestamp=now,
                            payload=SessionInterruptedPayload(
                                session_id=admission.session_id, phase="process_exit", interrupted_at=now,
                                code="user_interrupt" if interrupted else "execution_lost",
                                message="重启后结算原打断" if interrupted else loss_message, resumable=False,
                            ),
                        ))
                        reconciled += 1
                        continue
                await self._job_service.restore_active_job(job)
                resumed_job_ids.add(job.job_id)
                restored = True
            finally:
                if not restored:
                    await claim.close()
        reconciled += await self._message_stream_store.reconcile_unfinished_streams(
            resumed_job_ids=resumed_job_ids, terminal_status_writer=self._terminal_status_writer,
        )
        return reconciled

    async def _blockers(self) -> list[RuntimeDrainBlockerDTO]:
        blockers: list[RuntimeDrainBlockerDTO] = []
        for job in await self._job_service.drain_blockers():
            blockers.append(
                RuntimeDrainBlockerDTO(
                    kind="job",
                    resource_id=job.job_id,
                    session_id=job.session_id,
                    status=job.status.value,
                    detail=job.phase,
                )
            )
            for tool_name in job.tool_names:
                blockers.append(
                    RuntimeDrainBlockerDTO(
                        kind="tool",
                        resource_id=f"{job.job_id}:{tool_name}",
                        session_id=job.session_id,
                        status="running",
                        detail=tool_name,
                    )
                )
        for task in self._background_task_registry.list_active_handles():
            blockers.append(
                RuntimeDrainBlockerDTO(
                    kind="background_task",
                    resource_id=task.task_id,
                    session_id=task.session_id,
                    status=task.status,
                    detail=task.task_name,
                )
            )
        return blockers

    async def _drain_result(self) -> RuntimeDrainResultDTO:
        return RuntimeDrainResultDTO(
            lifecycle_state=self._lifecycle_state,
            accepting_jobs=self._job_service.accepting_jobs,
            blockers=await self._blockers(),
        )
