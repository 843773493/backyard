"""将委派的原执行结果交给父 Thread，沿原准入身份恢复投递。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import replace

from boxteam_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.session_subagent import OwnerThreadCreationFactoryProtocol
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.failures import bounded_failure_text
from app.core.job_event_bus import EventType
from app.prompting import PromptSection, internal_message_factory
from app.schemas.event import Event
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.mapping.itemized.thread_seed import frozen_thread_seed
from app.services.orchestration.event_stream.contracts import SuccessfulToolCall
from app.services.orchestration.execution_step.ports import CompletionObligation
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher

logger = logging.getLogger(__name__)


def delegated_report_obligation(
    metadata: Mapping[str, object],
    read_behavior: Callable[[], Mapping[str, object]],
) -> CompletionObligation | None:
    if metadata.get("source") != "session_subagent_delegation":
        return None
    required = read_behavior().get("require_delegated_report", False)
    if not isinstance(required, bool):
        raise TypeError("Agent 运行时配置 require_delegated_report 必须是布尔值")
    if not required:
        return None
    parent = metadata.get("parent_session_id")
    if not isinstance(parent, str):
        raise RuntimeError("委派子会话首轮缺少 parent_session_id 元数据")  # noqa: TRY004 - 保留原执行错误类型。

    def accepts(call: SuccessfulToolCall) -> bool:
        return (
            call.tool_name == "send_message_to_session"
            and call.tool_args.get("target_session_id") == parent
            and call.tool_args.get("kind", "result") in {"question", "result"}
        )

    def reminder(attempt: int) -> str:
        return (
            "这是委派子会话的首轮任务。你输出了普通最终文本，但父 Agent 不会自动收到它。"
            "必须调用 send_message_to_session 把问题、失败说明或最终结果发送给父会话。"
            f"target_session_id={parent}。"
            f"这是第 {attempt} 次通信恢复；不要只再次输出普通最终文本。"
        )

    return CompletionObligation(
        kind="delegated_report_retry", accepts=accepts, reminder=reminder,
        retry_status="委派子 Agent 未通过会话工具报告，继续请求真实工具调用",
        failure=("委派子 Agent 返回了普通最终文本，但没有通过 send_message_to_session 向父会话报告。"
                 f" parent_session_id={parent}"),
        metadata={"parent_session_id": parent},
    )


class DelegatedResultDelivery:
    def __init__(self, *, factory: OwnerThreadCreationFactoryProtocol,
                 saver: RolloutCheckpointSaver, dispatcher: RuntimeSourceDispatcher) -> None:
        self._factory = factory
        self._saver = saver
        self._dispatcher = dispatcher
        self._tasks: set[asyncio.Task[None]] = set()
        self._error: BaseException | None = None
        self._closed = False

    async def on_event(self, event: Event) -> None:
        if event.type not in {EventType.JOB_COMPLETED, EventType.JOB_FAILED, EventType.JOB_CANCELLED} or self._closed:
            return
        payload = event.payload.model_dump()
        session_id = payload.get("session_id")
        if isinstance(session_id, str):
            self._spawn(self.deliver(session_id, event.job_id))

    def _spawn(self, coroutine: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self._error = task.exception()
            logger.error("child initial execution 回报失败", exc_info=(type(self._error), self._error, self._error.__traceback__))

    async def deliver(self, session_id: str, job_id: str) -> None:
        with self._factory.for_owner_session(session_id, read_only=True) as thread_owner:
            control = thread_owner.control_store
            intent = control.find_initial_execution_intent_by_job_id(job_id)
            if intent is None or intent.initial_state != "running":
                return
            record = control.get_thread_creation_record(intent.creation_idempotency_key)
        if record.task_reference is None:
            raise RuntimeError("delegated child 缺少冻结 parent thread address")
        parent_thread_id = json.loads(record.task_reference)["parent_thread_id"]
        source_id = f"subagent:{record.delegation_id}:result"
        idempotency_key = f"subagent-result:{intent.admission_idempotency_key}"
        if await self._dispatcher.recover_submission(
            session_id, parent_thread_id, source_id=source_id, idempotency_key=idempotency_key,
        ):
            return
        frozen = frozen_thread_seed(record)
        outcome = self._saver.runtime_execution_outcome(session_id, intent.thread_id, intent.execution_binding_id)
        if outcome == "unknown":
            return
        content, provenance = self._saver.execution_output(session_id, intent.thread_id, intent.execution_binding_id)
        failure = (
            None if outcome in {"completed", "completed_empty"}
            else self._terminal_failure(session_id, intent.thread_id, intent.job_id)
        )
        message = internal_message_factory.build(
            kind="generated_session_result",
            control=(
                "这是当前会话内 child thread 的执行结果。按任务结果继续处理；"
                "outcome 为 failed 时 failure 给出失败原因，不得把空结果当作已完成。"
            ),
            sections=(PromptSection("control_context", {"outcome": outcome, "failure": failure}),
                      PromptSection("generated_session_result", content)),
            display_content=(
                "委派任务已结束，正在处理返回结果。" if failure is None
                else f"委派任务失败：{failure['message']}"
            ),
            display_provenance=replace(provenance, delegation_id=record.delegation_id),
        )
        gateway_token = set_current_gateway_id(frozen.gateway_id)
        request_token = set_current_request_id(frozen.request_id)
        try:
            await self._dispatcher.submit(
                session_id, parent_thread_id, message,
                source_id=source_id, idempotency_key=idempotency_key, task_trigger="follow_up",
            )
        finally:
            reset_current_request_id(request_token)
            reset_current_gateway_id(gateway_token)

    def _terminal_failure(self, session_id: str, thread_id: str, job_id: str) -> dict[str, str] | None:
        """子执行失败时读取原终态 failure，避免父线程只看到空结果、没有原因。"""
        try:
            admission = self._saver.execution_admission_for_job(
                session_id, thread_id=thread_id, job_id=job_id,
            )
            terminal = self._saver.execution_terminal_result(admission)
        except (KeyError, ValueError):
            # 准入尚未提交时不伪造原因；outcome 仍会如实告诉父线程执行失败。
            return None
        failure = None if terminal is None else terminal.failure
        if not isinstance(failure, dict):
            return None
        code, message = failure.get("code"), failure.get("message")
        if not isinstance(code, str) or not isinstance(message, str):
            return None
        return {
            "code": bounded_failure_text(code, max_bytes=128),
            "message": bounded_failure_text(message),
        }

    async def stop(self) -> None:
        self._closed = True
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        if self._error is not None:
            raise BaseExceptionGroup("child execution 回报失败", [self._error])
