"""Agent 执行的取消、失败与 execution-lost 终态处理。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.agents.checkpoint_recovery import CheckpointRecoveryRejectedError
from app.core.failures import execution_failure_message, public_error, report_failure
from app.core.job_event_bus import EventType
from app.core.session_interrupt_state import JobInterrupt
from app.core.turn_execution_scope import ScopeCancelledError
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.services.business.runtime_reminder import (
    submit_execution_interruption_reminder,
)
from app.services.orchestration.event_stream.contracts import (
    AgentEventStreamTimeoutError,
)
from app.services.orchestration.execution.reminders import cancelled_error_reason

STRUCTURED_CANCELLATION_REASONS = frozenset(
    {
        "job_startup_timeout",
        "job_timeout",
        "scope_deadline_exceeded",
        "tool_dispatch_timeout",
    }
)


async def handle_execution_cancelled(
    *,
    cancellation_error: asyncio.CancelledError,
    interrupt: JobInterrupt | None,
    state: Any,
    message_stream_runtime: Any,
    message_stream_writer: Any,
    checkpointer: Any,
    session_id: str,
    thread_id: str,
    job_id: str,
    admission: ExecutionAdmission | None,
    checkpoint_ns: str,
    logger: logging.Logger,
) -> None:
    """完成取消事实收口；调用方随后重新抛出 CancelledError。"""
    if admission is None:
        return
    if (admission.session_id, admission.thread_id, admission.job_id) != (session_id, thread_id, job_id):
        raise ValueError("取消收尾与原 execution admission 归属冲突")
    turn_id, execution_id = admission.turn_id, admission.execution_id
    user_interrupt = interrupt is not None and interrupt.request_id is not None
    cancellation_reason = cancelled_error_reason(cancellation_error)
    pending_tool_calls = (
        message_stream_runtime.pending_tool_calls()
        if message_stream_runtime is not None and not user_interrupt else ()
    )
    complete_pending_tool_call_ids = [
        tool_call_id
        for tool_call_id, _tool_name, arguments_complete in pending_tool_calls
        if arguments_complete
    ]
    failure_code = (
        "user_interrupt"
        if user_interrupt
        else "job_startup_timeout"
        if cancellation_reason == "job_startup_timeout"
        else "job_timeout"
        if cancellation_reason == "job_timeout"
        else "scope_deadline_exceeded"
        if cancellation_reason == "scope_deadline_exceeded"
        else "tool_dispatch_timeout"
        if complete_pending_tool_call_ids
        else "execution_lost"
    )
    if failure_code != "execution_lost" and not (interrupt is not None and interrupt.reminder_persisted):
        try:
            if interrupt is not None and interrupt.persist_reminder is not None:
                await interrupt.persist_reminder()
            else:
                await asyncio.to_thread(
                    submit_execution_interruption_reminder,
                    checkpointer=checkpointer,
                    session_id=session_id,
                    thread_id=thread_id,
                    active_tool_name=state.tool_name,
                    checkpoint_source=("interrupt" if user_interrupt else failure_code),
                    event_identity=turn_id or execution_id or job_id,
                    execution_id=execution_id,
                )
            logger.info(
                "[agent_execution_service] cancellation runtime reminder submitted: "
                "turn_id=%s code=%s",
                turn_id,
                failure_code,
            )
        except Exception as reminder_error:  # noqa: BLE001 — 提醒写入失败须记录，原取消结算继续。
            report_failure(
                reminder_error,
                detail=f"[agent_execution_service] cancellation runtime reminder submission failed: turn_id={turn_id}",
                diagnostic_logger=logger,
            )
    if user_interrupt:
        if message_stream_runtime is not None:
            await message_stream_runtime.finalize_interruption_facts()
            if turn_id is None:
                await message_stream_runtime.complete_model(
                    outcome="user_interrupt", reason="用户中断 internal execution",
                )
        # 显式取消由 Job 在执行器退出后提交终态并发布流事件。
        return
    failure_message = (
        "Job 启动超过等待首个模型/工具事件的上限"
        if failure_code == "job_startup_timeout"
        else "Job 因长时间没有真实进展而停止"
        if failure_code == "job_timeout"
        else (
            "模型工具调用参数已完整，但工具执行分派在取消前没有启动: "
            f"tool_calls={complete_pending_tool_call_ids}"
        )
        if failure_code == "tool_dispatch_timeout"
        else "AgentLoop 因内部取消而结束，未收到用户中断请求"
    )
    if message_stream_runtime is not None:
        await message_stream_runtime.fail_pending_tool_calls(
            completion_reason=failure_code,
            error=failure_message,
        )
        await message_stream_runtime.fail_active_tool_executions(
            completion_reason=failure_code,
            error=failure_message,
        )
        await message_stream_runtime.fail_model(
            code=failure_code,
            message=failure_message,
        )
    mark_execution_lost = getattr(checkpointer, "mark_execution_lost", None)
    if not callable(mark_execution_lost):
        raise TypeError("v2 checkpoint saver 缺少可调用端口: mark_execution_lost")
    await asyncio.to_thread(
        mark_execution_lost,
        session_id,
        thread_id=thread_id,
        turn_id=turn_id,
        execution_id=execution_id,
        reason=failure_code,
        checkpoint_ns=checkpoint_ns,
        failure={"code": failure_code, "message": failure_message},
    )
    if message_stream_writer is not None:
        await message_stream_writer.close_from_execution(checkpointer, admission)



async def handle_execution_failure(
    *,
    error: Exception,
    interrupt_state: Any,
    message_stream_runtime: Any,
    message_stream_writer: Any,
    checkpointer: Any,
    session_id: str,
    thread_id: str,
    job_id: str,
    admission: ExecutionAdmission | None,
    checkpoint_ns: str,
    publish: Callable[[str, dict[str, Any]], Awaitable[None]],
    logger: logging.Logger,
) -> None:
    """区分确定业务失败与取消/失联，收敛同一 v2 execution 终态。"""
    if admission is not None and (admission.session_id, admission.thread_id, admission.job_id) != (session_id, thread_id, job_id):
        raise ValueError("失败收尾与原 execution admission 归属冲突")
    turn_id = admission.turn_id if admission is not None else None
    execution_id = admission.execution_id if admission is not None else None
    failure_message = report_failure(
        error, detail=execution_failure_message(error), diagnostic_logger=logger,
        extra={
            "session_id": session_id, "thread_id": thread_id, "job_id": job_id,
            "turn_id": turn_id, "execution_id": execution_id,
        },
    )
    if admission is None:
        await publish(EventType.ERROR, {"error": failure_message, "phase": "agent_execution"})
        return
    failure_code = (
        error.code
        if isinstance(error, AgentEventStreamTimeoutError)
        else error.reason
        if isinstance(error, ScopeCancelledError)
        and error.reason in STRUCTURED_CANCELLATION_REASONS
        else "execution_lost"
        if isinstance(error, (ScopeCancelledError, CheckpointRecoveryRejectedError))
        else "execution_error"
    )
    failure = public_error(error, code=failure_code, stage="agent_execution")
    if isinstance(error, ScopeCancelledError) and failure_code != "execution_lost":
        try:
            await asyncio.to_thread(
                submit_execution_interruption_reminder,
                checkpointer=checkpointer,
                session_id=session_id,
                thread_id=thread_id,
                active_tool_name=interrupt_state.tool_name,
                checkpoint_source=failure_code,
                event_identity=turn_id or execution_id or job_id,
                execution_id=execution_id,
            )
        except Exception as reminder_error:  # noqa: BLE001 — 提醒写入失败须记录，原 scope 失败结算继续。
            report_failure(
                reminder_error,
                detail=f"[agent_execution_service] scope failure runtime reminder submission failed: turn_id={turn_id}",
                diagnostic_logger=logger,
            )
    if message_stream_runtime is not None:
        await message_stream_runtime.fail_pending_tool_calls(
            completion_reason=failure_code,
            error=failure_message,
        )
        await message_stream_runtime.fail_active_tool_executions(
            completion_reason=failure_code,
            error=failure_message,
        )
        await message_stream_runtime.fail_model(
            code=failure_code,
            message=failure_message,
        )
    if failure_code in {"execution_error", "model_idle_timeout"}:
        await asyncio.to_thread(
            checkpointer.converge_execution,
            session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            execution_id=execution_id,
            failure=failure,
            outcome="failed",
            turn_status="failed" if turn_id is not None else None,
            checkpoint_ns=checkpoint_ns,
        )
    else:
        await asyncio.to_thread(
            checkpointer.mark_execution_lost,
            session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            execution_id=execution_id,
            reason=failure_code,
            checkpoint_ns=checkpoint_ns,
            failure=failure,
        )
    if message_stream_writer is not None:
        await message_stream_writer.close_from_execution(checkpointer, admission)
    await publish(EventType.ERROR, {"error": failure_message, "phase": "agent_execution"})


__all__ = [
    "STRUCTURED_CANCELLATION_REASONS",
    "handle_execution_cancelled",
    "handle_execution_failure",
]
