"""Session 用户打断服务：取消正在运行的任务，并在进程内通知。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from datetime import UTC, datetime

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_read import SessionThreadReaderProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import EventType
from app.core.phase_observer import observe_phase
from app.core.session_interrupt_state import SessionInterruptState
from app.core.shielded_cleanup import run_sync_shielded
from app.core.turn_execution_scope import (
    AgentControlCommand,
    TurnControlCoordinator,
    TurnExecutionScopeRegistry,
)
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    TurnExecutionInterrupt,
)
from app.schemas.internal_v2.common import ControlAction
from app.schemas.internal_v2.job import JobControlRequest, JobControlResponseDTO
from app.schemas.internal_v2.session import SessionInterruptResultDTO
from app.services.business.message_service import MessageService
from app.services.business.runtime_reminder import (
    build_user_interrupt_reminder,
)
from app.services.infrastructure.message_stream_store import (
    MessageStreamExpiredError,
    MessageStreamStore,
)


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
            accepted = await run_sync_shielded(self._message_service.turn_execution_interrupt, admission)
        else:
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
        admission = self._job_service.active_thread_execution_admission(session_id, thread_id)
        if admission is None:
            if execution_id is not None:
                raise ClientStateConflictError("打断目标已不再执行，请刷新后重试")
            raise ValueError(f"SessionThread {session_id}/{thread_id} 当前没有正在运行的任务")

        if execution_id is not None and admission.execution_id != execution_id:
            raise ClientStateConflictError("打断目标已不再执行，请刷新后重试")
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

        projection: asyncio.Task[None] | None = None
        cancellation: asyncio.Task[None] | None = None
        control_result: JobControlResponseDTO | None = None

        def prepare_cancellation() -> None:
            nonlocal cancellation
            interrupt = self._job_service.accept_user_interrupt(admission, interrupt_request_id)
            if turn_id is None:
                # 内部执行的提示和中断在同一事务中提交。
                interrupt.reminder_persisted = True
            elif interrupt.persist_reminder is None and not interrupt.reminder_persisted:
                reminder_lock = asyncio.Lock()

                async def persist_reminder() -> None:
                    # 执行收尾可在通知返回前开始，失败后也只重试原身份和冻结正文。
                    async with reminder_lock:
                        if not interrupt.reminder_persisted:
                            await run_sync_shielded(
                                self._append_interrupt_reminder, session_id=session_id, thread_id=thread_id,
                                execution_id=admission.execution_id, reminder=reminder, metadata=metadata,
                            )
                            interrupt.reminder_persisted = True
                            interrupt.persist_reminder = None

                interrupt.persist_reminder = persist_reminder

            async def cancel_job() -> None:
                nonlocal control_result
                try:
                    control_result = await self._job_service.control(
                        admission.job_id, JobControlRequest(action=ControlAction.cancel),
                        interrupt_request_id=interrupt_request_id,
                    )
                finally:
                    if interrupt.persist_reminder is not None:
                        await interrupt.persist_reminder()

            # 与 scope 广播同轮发出，不能等异步 abort hook 或 inbox 结算。
            cancellation = asyncio.create_task(cancel_job())

        gate = commit_admission if commit_admission is not None else self._session_service.session_read_admission(session_id)
        try:
            if turn_id is None:
                async with AsyncExitStack() as settlement, gate:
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
                            if registry is not None:
                                settlement.push_async_callback(registry.cancel, admission.execution_id, accepted.reason)
                            prepare_cancellation()
                if accepted is None:
                    if not isinstance(result, str):
                        raise RuntimeError("内部中断缺少接受事实或终态拒绝")
                    if execution_id is not None:
                        raise ClientStateConflictError("打断目标已结束，请刷新后重试")
                    return SessionInterruptResultDTO(
                        execution_id=admission.execution_id,
                        session_id=session_id, thread_id=thread_id, job_id=admission.job_id,
                        status={"completed_empty": "completed", "execution_lost": "failed"}.get(result, result),
                        interrupt_request_id=interrupt_request_id, phase=phase,
                        tool_name=tool_name, interrupted_at=interrupted_at,
                    )
            else:
                request = TurnExecutionInterrupt(admission, interrupt_request_id, reason, reminder, metadata)
                scope = registry.execution_scope(session_id, thread_id, admission.execution_id) if registry else None
                terminal_status: str | None = None

                async def decide(command: AgentControlCommand | None, accepted: Callable[[], None]) -> dict[str, object]:
                    nonlocal projection, terminal_status
                    if command is not None and command.command_id != request.interrupt_request_id:
                        raise RuntimeError("打断命令与原请求身份不一致")

                    def deliver(result: TurnExecutionInterrupt) -> None:
                        nonlocal projection, reminder, metadata
                        # 持久裁决到内存关门之间不让出事件循环，先广播，展示按原流排队。
                        reminder, metadata = result.reminder, dict(result.response_metadata)
                        self._message_stream_store.stage_interrupt(result)
                        accepted()
                        projection = asyncio.create_task(self._project_interrupt(result))

                    try:
                        result = self._message_service.request_turn_execution_interrupt(request)
                    except Exception:
                        # 只按原控制身份核实失回执，不能凭 inbox 或展示写入成功推断已受理。
                        recovered = self._message_service.turn_execution_interrupt(admission)
                        if recovered is not None and recovered.payload == request.payload:
                            deliver(recovered)
                        raise
                    if isinstance(result, str):
                        terminal_status = result
                        rejection = "already_terminal"
                    elif result.interrupt_request_id != interrupt_request_id:
                        rejection = "already_interrupting"
                    else:
                        deliver(result)
                        return {"type": "interrupt.requested"}
                    projection = asyncio.create_task(self._project_interrupt(request, rejection=rejection))
                    return {"type": "interrupt.rejected", "reason": rejection}

                if scope is not None and scope.control_inbox is not None:
                    interrupt_event = await TurnControlCoordinator(
                        scope=scope, inbox=scope.control_inbox, decide=decide,
                    ).submit_interrupt(
                        command_id=interrupt_request_id, idempotency_key=interrupt_request_id,
                        reason=reason, source=collaboration_source,
                        on_accepted=prepare_cancellation, admission=gate,
                    )
                else:
                    async with AsyncExitStack() as settlement, gate:
                        def cancel_early() -> None:
                            current = registry.execution_scope(session_id, thread_id, admission.execution_id) if registry else None
                            if current is not None:
                                settlement.push_async_callback(current.cancel, reason)
                            prepare_cancellation()

                        interrupt_event = await decide(None, cancel_early)
                if interrupt_event.get("type") == "interrupt.rejected" or interrupt_event.get("status") == "rejected":
                    if execution_id is not None or terminal_status is None:
                        raise ClientStateConflictError("打断目标已结束或已受理其它打断，请刷新后重试")
                    return SessionInterruptResultDTO(
                        execution_id=admission.execution_id, session_id=session_id, thread_id=thread_id, job_id=admission.job_id,
                        status={"completed_empty": "completed", "execution_lost": "failed",
                                "cancelled": "interrupted"}.get(terminal_status, terminal_status),
                        interrupt_request_id=interrupt_request_id, phase=phase, tool_name=tool_name, interrupted_at=interrupted_at,
                    )
        finally:
            try:
                if cancellation is not None:
                    await run_cleanup_shielded(lambda: cancellation, propagate_cancel=True)
            finally:
                if projection is not None:
                    await run_cleanup_shielded(lambda: projection, propagate_cancel=True)

        if control_result is None:
            raise ClientStateConflictError("原执行已处理该打断，请核对控制状态")
        if collaboration_source is not None:
            await observe_phase(interrupt_request_id, "communication.interrupt.accepted", details=collaboration_source)
        if self._job_event_bus is not None:
            await self._job_event_bus.publish(
                job_id=admission.job_id,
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
            job_id=admission.job_id,
            status=control_result.status.value,
            interrupt_request_id=interrupt_request_id,
            phase=phase,
            tool_name=tool_name,
            interrupted_at=interrupted_at,
        )

    async def _project_interrupt(self, request: TurnExecutionInterrupt, *, rejection: str | None = None) -> None:
        admission = request.admission
        record = await run_sync_shielded(
            self._message_service.execution_queue_record, admission.session_id, admission.thread_id, admission.job_id,
        )
        if record.cursor.admission != admission:
            raise RuntimeError(f"活动 Job 与原准入绑定不一致: {admission.job_id}")
        if rejection is None:
            await self._message_stream_store.project_interrupt(request, started_at=record.turn_started_at)
            return
        assert admission.turn_id is not None
        try:
            writer = await self._message_stream_store.open(
                session_id=admission.session_id, thread_id=admission.thread_id, turn_id=admission.turn_id,
                job_id=admission.job_id, execution_id=admission.execution_id, started_at=record.turn_started_at,
            )
        except MessageStreamExpiredError as error:
            raise ClientStateConflictError("打断目标已结束，请刷新后重试") from error
        await writer.commit(
            "interrupt.rejected", {**request.payload, "reason": rejection}, event_id=request.interrupt_request_id,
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
