"""工作区执行的启动恢复、准入排空与强制停止编排。"""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from app.abstractions.execution_queue import ExecutionQueueProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.abstractions.turn_terminal_status import TurnTerminalStatusWriter
from app.agents.checkpoint_recovery import (
    CheckpointRecoveryRejectedError,
    UndispatchedApproval,
)
from app.core.failures import public_error
from app.core.identifier import create_prefixed_id
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import validate_workspace_id
from app.domain.itemized.execution_admission import EXECUTION_LOST_MESSAGE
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
from app.services.business.runtime_reminder import submit_runtime_reminder
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry
from app.services.orchestration.thread_recovery import (
    RecoveryOwnershipError,
    ThreadRecovery,
)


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
        thread_recovery: ThreadRecovery | None = None,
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
        self._recovery = thread_recovery
        self.on_admission_reopened: Callable[[], None] | None = None

    def hold_startup_execution(self) -> None:
        """允许挂载及读取验证，但保留启动恢复和原持久队列的调度门。"""
        self._job_service.close_admission()
        self._lifecycle_state = "draining"

    @property
    def startup_reconciliation_errors(self) -> list[dict[str, str]]:
        """返回启动恢复被拒的检查点信息，供健康检查暴露。"""
        return self._startup_reconciliation_errors + (self._recovery.failures if self._recovery else [])

    async def retry_thread_recovery(self, session_id: str, thread_id: str) -> bool:
        if self._recovery is None or self._recovery.failure(session_id, thread_id) is None:
            return False
        await self._recovery.ensure_ready(session_id, thread_id)
        return True

    async def status(self) -> RuntimeInfoDTO:
        if self._recovery is not None:
            self._recovery.assert_healthy()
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
        if self._recovery is not None:
            await self._recovery.resume_deferred()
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

    async def reconcile_stale_executions(self, session_id: str, thread_id: str) -> int:
        """保留首个 Provider 前的原 runtime 准入，恢复安全 checkpoint，其余执行标为丢失。"""
        reconciled = 0
        resumed_job_ids: set[str] = set()
        pauses, records = await self._execution_queue_service.startup_state(session_id, thread_id)
        writer = self._terminal_status_writer
        pending = []
        active_job_ids: set[str] = set()
        for record in records:
            admission = record.cursor.admission
            if admission.job_id in active_job_ids:
                raise RuntimeError(f"活跃执行队列中的 Job owner 冲突: job_id={admission.job_id}")
            active_job_ids.add(admission.job_id)
            if self._job_service.owns_recovery_claim(record):
                resumed_job_ids.add(admission.job_id)
                continue
            if writer is None:
                raise RuntimeError("启动恢复缺少 canonical terminal owner")
            committed = await run_sync_shielded(writer.execution_terminal_result, admission)
            if committed is None and record.phase != "queued":
                pending.append(record)

        # 原终态事务已负责收尾队列。校验全部活跃准入后再恢复门和未结执行。
        self._job_service.restore_paused_threads(pauses)
        for record in pending:
            admission = record.cursor.admission
            claim = await self._execution_queue_service.claim(record)
            if claim is None:
                # 本地工作区没有备用 runtime 接管协议；不能跳过队首后宣告启动成功。
                raise RecoveryOwnershipError(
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
                if admission.turn_id is None:
                    interrupted = await run_sync_shielded(writer.internal_execution_interrupt, admission) is not None
                else:
                    request_interrupt = await run_sync_shielded(writer.turn_execution_interrupt, admission)
                    if request_interrupt is not None:
                        await run_sync_shielded(
                            submit_runtime_reminder, checkpointer=writer, session_id=admission.session_id,
                            thread_id=admission.thread_id, execution_id=admission.execution_id,
                            reminder=request_interrupt.reminder, response_metadata=request_interrupt.response_metadata,
                            checkpoint_source="user_interrupt", event_identity=request_interrupt.interrupt_request_id,
                        )
                        await self._message_stream_store.project_interrupt(
                            request_interrupt, started_at=claim.record.turn_started_at,
                        )
                    # 旧版只留展示请求时，同样不能重放在途执行或声称已确认停止。
                    interrupted = request_interrupt is not None or await self._message_stream_store.has_unconfirmed_interrupt(admission)
                if interrupted and paused:
                    pause = await self._execution_queue_service.pause_state(admission.session_id, admission.thread_id)
                    if pause is not None and pause.execution_id == admission.execution_id:
                        # 已接受打断时保留排队输入的暂停门，撤销对原执行的继续资格。
                        await self._execution_queue_service.pause(admission.session_id, admission.thread_id, execution_id=None)
                if interrupted or paused or not await self._execution_queue_service.before_dispatch(claim.record):
                    loss_message = EXECUTION_LOST_MESSAGE
                    failure = None
                    try:
                        if not interrupted and not paused:
                            job.resume_checkpoint_id = await self._pending_tool_checkpoint_id(job)
                    except CheckpointRecoveryRejectedError as error:
                        failure = public_error(error, code="execution_lost", stage="agent_execution")
                        loss_message = failure["message"]
                        if isinstance(error, UndispatchedApproval):
                            failure["details"]["undispatched_approval"] = error.evidence
                        else:
                            self._startup_reconciliation_errors.append({
                                "session_id": job.session_id, "thread_id": job.thread_id, "job_id": job.job_id,
                                "error_type": type(error).__name__, "message": loss_message,
                            })
                    if job.resume_checkpoint_id is None:
                        if self._terminal_status_writer is None:
                            raise RuntimeError("无法安全恢复的执行缺少 canonical terminal owner")
                        verified_stream = await self._message_stream_store.reconcile_job_tools(
                            admission=admission, terminal_status_writer=self._terminal_status_writer,
                        )
                        if verified_stream is not None:
                            # 所有已登记尝试均已有配对结果。只对该次执行中仍缺结果的完整声明有效。
                            failure = failure or {"code": "execution_lost", "message": loss_message}
                            failure.setdefault("details", {})["verified_tool_stream"] = verified_stream
                        if not self._terminal_status_writer.mark_job_terminal_status(
                            session_id=admission.session_id, thread_id=admission.thread_id,
                            job_id=job.job_id, status="execution_lost", failure=failure,
                        ):
                            raise RuntimeError("原持久执行缺少 terminal admission")
                        now = datetime.now(UTC)
                        await self._trace_event_store.append(admission.session_id, SessionInterruptedEvent(
                            event_id=create_prefixed_id("evt"), job_id=job.job_id, agent_id="runtime_reconciler", timestamp=now,
                            payload=SessionInterruptedPayload(
                                session_id=admission.session_id, phase="process_exit", interrupted_at=now,
                                code="execution_lost",
                                message="重启前收到打断，无法确认原执行是否停止" if interrupted else loss_message, resumable=False,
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
        reconciled += await self._message_stream_store.reconcile_thread(
            session_id, thread_id,
            resumed_job_ids=resumed_job_ids, terminal_status_writer=self._terminal_status_writer,
        )
        return reconciled

    async def _blockers(self) -> list[RuntimeDrainBlockerDTO]:
        blockers: list[RuntimeDrainBlockerDTO] = []
        for job in await self._job_service.drain_blockers(
            preserve_paused_queue=self._lifecycle_state != "ready",
        ):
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
