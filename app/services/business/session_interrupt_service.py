"""Session 用户打断服务：取消正在运行的任务，并在进程内通知。"""
from __future__ import annotations

from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime

from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_read import SessionThreadReaderProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import EventType
from app.core.phase_observer import observe_phase
from app.core.session_interrupt_state import SessionInterruptState
from app.core.turn_execution_scope import (
    TurnControlCoordinator,
    TurnExecutionScopeRegistry,
)
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.schemas.internal_v2.common import ControlAction
from app.schemas.internal_v2.job import JobControlRequest
from app.schemas.internal_v2.session import SessionInterruptResultDTO
from app.services.business.job.lifecycle import PAUSABLE_JOB_STATUSES
from app.services.business.message_service import MessageService
from app.services.business.runtime_reminder import (
    build_user_interrupt_reminder,
)
from app.services.infrastructure.message_stream_store import MessageStreamStore


class SessionInterruptService:
    def __init__(
        self,
        *,
        job_service: JobServiceProtocol,
        job_event_bus: JobEventBusProtocol,
        message_service: MessageService,
        message_stream_store: MessageStreamStore,
        session_service: SessionThreadReaderProtocol,
        execution_scope_registry: TurnExecutionScopeRegistry | None = None,
    ) -> None:
        self._job_service = job_service
        self._job_event_bus = job_event_bus
        self._message_service = message_service
        self._message_stream_store = message_stream_store
        self._session_service = session_service
        self._execution_scope_registry = execution_scope_registry

    async def requested_interrupt_id(self, admission: ExecutionAdmission) -> str | None:
        if admission.turn_id is not None:
            return await self._message_stream_store.requested_interrupt_id(admission)
        accepted = self._message_service.internal_execution_interrupt(admission)
        return None if accepted is None else accepted.interrupt_request_id

    async def interrupt(
        self, session_id: str, *, thread_id: str | None = None, execution_id: str | None = None,
        interrupt_request_id: str | None = None,
        collaboration_source: dict[str, object] | None = None,
        commit_admission: AbstractAsyncContextManager[None] | None = None,
    ) -> SessionInterruptResultDTO:
        # 仅在解析身份时持有读准入；JobService 自有准入不可嵌套同一 Session gate。
        async with self._session_service.session_read_admission(session_id):
            target_thread = (
                await self._session_service.resolve_main_thread(session_id)
                if thread_id is None
                else await self._session_service.resolve_thread(session_id, thread_id)
            )
        return await self._interrupt_thread(
            session_id, target_thread, execution_id, interrupt_request_id, collaboration_source, commit_admission,
        )

    async def _interrupt_thread(
        self, session_id: str, thread_id: str, execution_id: str | None, interrupt_request_id: str | None,
        collaboration_source: dict[str, object] | None,
        commit_admission: AbstractAsyncContextManager[None] | None,
    ) -> SessionInterruptResultDTO:
        # 活动执行已在 Job owner 内；停止准入内不能恢复队列或申请新的 preparation。
        jobs = await self._job_service.list()
        active_job = next(
            (
                job
                for job in jobs
                if job.session_id == session_id and job.thread_id == thread_id
                and job.status in PAUSABLE_JOB_STATUSES
            ),
            None,
        )
        if active_job is None:
            if execution_id is not None:
                raise ClientStateConflictError("打断目标已不再执行，请刷新后重试")
            raise ValueError(f"SessionThread {session_id}/{thread_id} 当前没有正在运行的任务")

        # 选中后冻结 Job，绑定已消失时明确失败，不能重选后继执行或其它 Thread。
        record = self._message_service.execution_queue_record(session_id, thread_id, active_job.job_id)
        admission = record.cursor.admission
        if execution_id is not None and admission.execution_id != execution_id:
            raise ClientStateConflictError("打断目标已不再执行，请刷新后重试")
        if record.input.execution_binding != self._job_service.get_execution_binding(admission.job_id):
            raise RuntimeError(f"活动 Job 与原准入绑定不一致: {admission.job_id}")
        turn_id = admission.turn_id
        registry = self._execution_scope_registry

        state = SessionInterruptState.get(session_id, thread_id=thread_id)
        phase = state.phase or "text"
        tool_name = state.tool_name
        interrupted_at = datetime.now(UTC)
        exact_command = interrupt_request_id
        interrupt_request_id = interrupt_request_id or create_prefixed_id("intr")
        reason = "user_requested" if collaboration_source is None else "collaboration_requested"
        reminder, metadata = self._interrupt_reminder_payload(
            phase=phase, tool_name=tool_name, interrupted_at=interrupted_at,
            interrupt_request_id=interrupt_request_id, collaboration_source=collaboration_source,
        )

        cancellation_prepared = False

        def prepare_cancellation(*, reminder_persisted: bool = False) -> None:
            nonlocal cancellation_prepared
            interrupt = self._job_service.accept_user_interrupt(admission, interrupt_request_id)
            cancellation_prepared = True
            if not reminder_persisted:
                self._append_interrupt_reminder(
                    session_id=session_id, thread_id=thread_id,
                    execution_id=admission.execution_id, reminder=reminder, metadata=metadata,
                )
            interrupt.reminder_persisted = True

        try:
            if turn_id is None:
                async with commit_admission if commit_admission is not None else self._session_service.session_read_admission(session_id):
                    try:
                        result = self._message_service.request_internal_execution_interrupt(
                            admission, interrupt_request_id=interrupt_request_id,
                            reminder=reminder, response_metadata=metadata, reason=reason,
                        )
                    finally:
                        # 接受提交后 lease 结算失败也必须取消原 Job；读取 rollout
                        # 事实，不能凭创建 lease 或本地 callback 猜测接受成功。
                        accepted = self._message_service.internal_execution_interrupt(admission)
                        if accepted is not None:
                            if exact_command is not None and exact_command != accepted.interrupt_request_id:
                                raise ClientStateConflictError("原执行已接受另一条打断请求")
                            interrupt_request_id = accepted.interrupt_request_id
                            prepare_cancellation(reminder_persisted=True)
                if accepted is None:
                    if not isinstance(result, str):
                        raise RuntimeError("内部中断缺少接受事实或终态拒绝")
                    if execution_id is not None:
                        raise ClientStateConflictError("打断目标已结束，请刷新后重试")
                    return SessionInterruptResultDTO(
                        execution_id=admission.execution_id,
                        session_id=session_id, thread_id=thread_id, job_id=active_job.job_id,
                        status={"completed_empty": "completed", "execution_lost": "failed"}.get(result, result),
                        interrupt_request_id=interrupt_request_id, phase=phase,
                        tool_name=tool_name, interrupted_at=interrupted_at,
                    )
                if registry is not None:
                    await registry.cancel(admission.execution_id, reason)
            else:
                message_stream = await self._message_stream_store.open(
                    session_id=session_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    job_id=admission.job_id,
                    execution_id=admission.execution_id,
                    started_at=record.turn_started_at,
                )
                scope = registry.get(message_stream.turn_stream_id) if registry is not None else None
                if scope is not None and scope.control_inbox is not None:
                    interrupt_event = await TurnControlCoordinator(
                        scope=scope,
                        inbox=scope.control_inbox,
                        writer=message_stream,
                    ).submit_interrupt(
                        command_id=interrupt_request_id,
                        idempotency_key=interrupt_request_id,
                        reason=reason, source=collaboration_source,
                        on_accepted=prepare_cancellation, admission=commit_admission,
                    )
                else:
                    # AgentLoop 尚未完成 scope 注册时仍需先持久化控制事实；后续
                    # AgentExecutionService 会从消息流终态判断这次早期中断。
                    async with commit_admission if commit_admission is not None else nullcontext():
                        interrupt_event = await message_stream.commit(
                            "interrupt.requested",
                            {
                                "interrupt_request_id": interrupt_request_id,
                                "reason": reason,
                                **({"source": collaboration_source} if collaboration_source is not None else {}),
                            },
                            event_id=interrupt_request_id,
                        )
                    if interrupt_event["type"] != "interrupt.rejected":
                        try:
                            if collaboration_source is not None:
                                await observe_phase(interrupt_request_id, "communication.interrupt.accepted", details=collaboration_source)
                            prepare_cancellation()
                        finally:
                            if registry is not None:
                                await registry.cancel(message_stream.turn_stream_id, reason)
                if (interrupt_event["type"] == "interrupt.rejected" or
                        (exact_command is not None and interrupt_event.get("payload", {}).get("interrupt_request_id") != exact_command)):
                    if execution_id is not None:
                        raise ClientStateConflictError("打断目标已结束，请刷新后重试")
                    stream_state = await self._message_stream_store.get_state(
                        message_stream.turn_stream_id
                    )
                    return SessionInterruptResultDTO(
                        execution_id=admission.execution_id,
                        session_id=session_id,
                        thread_id=thread_id,
                        job_id=active_job.job_id,
                        status=str(stream_state["stream_status"]),
                        interrupt_request_id=interrupt_request_id,
                        phase=phase,
                        tool_name=tool_name,
                        interrupted_at=interrupted_at,
                    )
        finally:
            # 接受身份发布后，即使 reminder 或 scope hook 失败，也必须通知已冻结的 Job。
            if cancellation_prepared:
                control_result = await self._job_service.control(
                    active_job.job_id,
                    JobControlRequest(action=ControlAction.cancel),
                    interrupt_request_id=interrupt_request_id,
                )

        if self._job_event_bus is not None:
            await self._job_event_bus.publish(
                job_id=active_job.job_id,
                event_type=EventType.SESSION_INTERRUPTED,
                payload={
                    "session_id": session_id,
                    "phase": phase,
                    "tool_name": tool_name,
                    "interrupted_at": interrupted_at.isoformat(),
                    "interrupt_request_id": interrupt_request_id,
                },
                agent_id="session_interrupt_service",
            )

        return SessionInterruptResultDTO(
            execution_id=admission.execution_id,
            session_id=session_id,
            thread_id=thread_id,
            job_id=active_job.job_id,
            status=control_result.status.value,
            interrupt_request_id=interrupt_request_id,
            phase=phase,
            tool_name=tool_name,
            interrupted_at=interrupted_at,
        )

    def _append_interrupt_reminder(
        self,
        *,
        session_id: str,
        thread_id: str,
        execution_id: str,
        reminder: str,
        metadata: dict[str, object],
    ) -> bool:
        injected = self._message_service.submit_system_reminder(
            session_id=session_id,
            thread_id=thread_id,
            execution_id=execution_id,
            reminder=reminder,
            response_metadata=metadata,
            checkpoint_source="user_interrupt",
            event_identity=str(metadata["checkpoint_event_id"]),
        )
        if not injected:
            raise RuntimeError(
                f"执行打断时未找到可注入 system_reminder 的 checkpoint: "
                f"session_id={session_id} execution_id={execution_id}"
            )
        return injected

    @staticmethod
    def _interrupt_reminder_payload(
        *, phase: str, tool_name: str | None, interrupted_at: datetime,
        interrupt_request_id: str,
        collaboration_source: dict[str, object] | None,
    ) -> tuple[str, dict[str, object]]:
        reminder = build_user_interrupt_reminder(
            phase=phase, active_tool_name=tool_name, interrupted_at=interrupted_at,
        ) if collaboration_source is None else "获授权的协作 Thread 请求打断本次执行；此操作不是用户输入。"
        return reminder, {
            "phase": phase, "tool_name": tool_name,
            "source": "user_interrupt" if collaboration_source is None else "collaboration_interrupt",
            "user_initiated": collaboration_source is None, "interrupted_at": interrupted_at.isoformat(),
            "checkpoint_event_id": interrupt_request_id,
            **({"collaboration": collaboration_source} if collaboration_source is not None else {}),
        }
