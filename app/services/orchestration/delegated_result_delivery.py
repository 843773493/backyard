"""将委派的原执行结果交给父 Thread，沿原准入身份恢复投递。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict, deque
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.state_conflict import ClientStateConflictError
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.failures import bounded_failure_text
from app.core.job_event_bus import EventType
from app.core.phase_observer import observe_phase
from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.access import SessionControlOpener
from app.core.session_control_store.execution_intent import ThreadExecutionIntent
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.prompting import PromptSection, internal_message_factory
from app.schemas.event import Event
from app.services.business.communication.addresses import GlobalThreadAddress
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.mapping.itemized.thread_seed import frozen_thread_seed
from app.services.orchestration.event_stream.contracts import SuccessfulToolCall
from app.services.orchestration.execution_step.ports import CompletionObligation
from app.services.orchestration.runtime_source_dispatcher import (
    RuntimeSourceDispatcher,
    background_result_identity,
)

if TYPE_CHECKING:
    from app.services.orchestration.communication.service import (
        SessionCommunicationService,
    )
    from app.services.orchestration.thread_recovery import ThreadRecovery

logger = logging.getLogger(__name__)

_EXPLICIT_REPORT_PREFIX = "delegated-final:"


def _explicit_report_identity(admission_idempotency_key: str) -> str:
    return _EXPLICIT_REPORT_PREFIX + admission_idempotency_key


def _automatic_report_identity(admission_idempotency_key: str) -> str:
    return f"subagent-result:{admission_idempotency_key}"


def read_delegation_tree(
    control: SessionControlStore, saver: RolloutCheckpointSaver, session_id: str, roots: set[str],
) -> list[dict[str, object]]:
    """只读成员发出的委派，不把同 Session 的平级团队、普通 Fork 或成员启动当作子任务。"""
    children = defaultdict(list)
    for intent, parent, delegation_id, report in control.active_delegations():
        if intent.session_id != session_id:
            raise RuntimeError("委派不属于当前 Session")
        children[parent].append((intent, delegation_id, report))
    pending = deque((root, 0) for root in sorted(roots))
    seen = set(roots)
    rows = []
    while pending:
        parent, depth = pending.popleft()
        for intent, delegation_id, report in children.get(parent, ()):
            child = intent.thread_id
            if child in seen:
                continue
            seen.add(child)
            pending.append((child, depth + 1))
            bound = intent.state == "bound"
            outcome = saver.runtime_execution_outcome(session_id, child, intent.execution_binding_id) if bound else None
            key = intent.admission_idempotency_key
            delivery = "not_requested"
            disposition = None
            if report and bound:
                operation, _ = background_result_identity(session_id, parent, _automatic_report_identity(key))
                receipt = saver.composer_queue_receipt(session_id, parent, operation)
                delivery = "pending"
                if receipt is None:
                    outgoing = control.get_communication_outbox(_explicit_report_identity(key))
                    if outgoing is not None:
                        try:
                            inbox = control.get_communication_inbox(outgoing.communication_id)
                        except KeyError:
                            delivery = "not_delivered" if outgoing.state in {"failed", "cancelled"} else "unconfirmed"
                        else:
                            if inbox.target_thread_id != parent:
                                raise RuntimeError("委派报告回执与原父线程不一致")
                            receipt = saver.composer_queue_receipt(session_id, parent, inbox.admission_id)
                            if inbox.state in {"failed", "cancelled"} or inbox.terminal_outcome == "withdrawn":
                                delivery = "not_delivered"
                if receipt is not None:
                    disposition = receipt.disposition
                    delivery = {"queued": "queued", "pending_steering": "queued", "opened": "delivered",
                                "applied": "delivered", "withdrawn": "not_delivered",
                                "not_applied": "not_delivered"}[disposition]
            elif report:
                delivery = "cancelled" if intent.state == "cancelled" else "awaiting_admission"
            rows.append({
                "thread_id": child, "parent_thread_id": parent, "depth": depth + 1,
                "delegation_id": delegation_id, "admission_state": intent.state,
                "execution_id": intent.execution_binding_id if bound else None, "execution_outcome": outcome,
                "delivery_state": delivery, "disposition": disposition,
            })
    return rows


def explicit_report_operation(
    store: SessionControlStore, execution: ExecutionAdmission, target: GlobalThreadAddress,
    *, delivery: Literal["start_or_steer_turn", "queue", "mailbox"],
) -> tuple[str, str] | None:
    """只有生成该委派结果的原执行能占用最终回报身份。"""
    intent = store.find_initial_execution_intent_by_job_id(execution.job_id)
    if intent is None:
        return None
    if (intent.thread_id, intent.execution_binding_id) != (execution.thread_id, execution.execution_id):
        raise RuntimeError("原委派与执行身份不一致")
    record = store.get_thread_creation_record(intent.creation_idempotency_key)
    if record.task_reference is None or record.task_seed is None:
        raise RuntimeError("原委派缺少冻结的回报信息")
    reference = json.loads(record.task_reference)
    seed = json.loads(record.task_seed)
    if seed.get("auto_report_result", True) and (
        target.session_id, target.thread_id, target.gateway_id,
    ) == (reference["parent_session_id"], reference["parent_thread_id"], seed["gateway_id"]):
        if frozen_thread_seed(record).result_delivery == "queue" and delivery != "queue":
            raise ClientStateConflictError("原委派已指定排队回报，最终结果须使用 queue 投递")
        return (
            _explicit_report_identity(intent.admission_idempotency_key),
            _automatic_report_identity(intent.admission_idempotency_key),
        )
    return None


def delegated_report_obligation(
    metadata: Mapping[str, object],
    read_behavior: Callable[[], Mapping[str, object]],
) -> CompletionObligation | None:
    if metadata.get("internal") is not True or metadata.get("source") != "session_subagent_delegation":
        return None
    required = read_behavior().get("require_delegated_report", False)
    if not isinstance(required, bool):
        raise TypeError("Agent 运行时配置 require_delegated_report 必须是布尔值")
    if not required:
        return None
    parent_session = metadata.get("parent_session_id")
    parent_thread = metadata.get("parent_thread_id")
    if not isinstance(parent_session, str) or not isinstance(parent_thread, str):
        raise RuntimeError("委派执行缺少精确发起 Thread 地址")  # noqa: TRY004 - 保留执行错误类型。

    def accepts(call: SuccessfulToolCall) -> bool:
        receipt = call.communication_receipt
        return (
            receipt is not None
            and receipt.delivery in {"start_or_steer_turn", "queue"}
            and receipt.kind in {"question", "result"}
            and (receipt.target.session_id, receipt.target.thread_id) == (parent_session, parent_thread)
            and (receipt.target.gateway_id, receipt.target.workspace_id)
            == (receipt.source.gateway_id, receipt.source.workspace_id)
        )

    def reminder(attempt: int) -> str:
        return (
            "此委派要求主动报告。请调用 send_message_to_thread 把问题或最终结果发给原 Thread，"
            f"设置 target_thread_id={parent_thread}，等待受理回执。"
            f"这是第 {attempt} 次通信恢复；不要只再次输出普通最终文本。"
        )

    return CompletionObligation(
        kind="delegated_report_retry", accepts=accepts, reminder=reminder,
        retry_status="委派子 Agent 未通过会话工具报告，继续请求真实工具调用",
        failure=("委派子 Agent 返回了普通最终文本，但没有通过 send_message_to_thread 向原 Thread 报告。"
                 f" parent_thread_id={parent_thread}"),
        metadata={"parent_thread_id": parent_thread},
    )


class DelegatedResultDelivery:
    def __init__(self, *, open_control: SessionControlOpener,
                 saver: RolloutCheckpointSaver, dispatcher: RuntimeSourceDispatcher,
                 communication: SessionCommunicationService,
                 recovery: ThreadRecovery) -> None:
        self._open_control = open_control
        self._saver = saver
        self._dispatcher = dispatcher
        self._communication = communication
        self._recovery = recovery
        self._tasks: set[asyncio.Task[None]] = set()
        self._error: BaseException | None = None
        self._closed = False

    async def on_event(self, event: Event) -> None:
        if event.type not in {EventType.JOB_COMPLETED, EventType.JOB_FAILED, EventType.JOB_CANCELLED} or self._closed:
            return
        payload = event.payload.model_dump()
        session_id = payload.get("session_id")
        if isinstance(session_id, str):
            self._spawn(self._settle_job(session_id, event.job_id))

    async def _settle_job(self, session_id: str, job_id: str) -> None:
        with self._open_control(session_id, read_only=True) as control:
            intent = control.find_initial_execution_intent_by_job_id(job_id)
        if intent is not None:
            await self._settle_report(intent)

    def observe_report_delivery(self, session_id: str, operation_id: str) -> None:
        """收件结算或撤回后复核回报，即使目标 Job 先结束或输入仍在排队。"""
        if not self._closed and operation_id.startswith(_EXPLICIT_REPORT_PREFIX):
            self._spawn(self._reconsider_report(session_id, operation_id))

    def delegated_work_pending(
        self, control: SessionControlStore, intent: ThreadExecutionIntent, outcome: str,
    ) -> bool:
        """使用 Thread owner 已读取的 intent/outcome 判断委派回报是否仍未结清。"""
        if intent.initial_state != "running" or intent.state != "bound" or outcome == "unknown":
            return False
        record = control.get_thread_creation_record(intent.creation_idempotency_key)
        if record.delegation_id is None:
            return False
        if record.task_reference is None or record.task_seed is None:
            raise RuntimeError("delegated child 缺少冻结 parent thread address 或 task seed")
        frozen = frozen_thread_seed(record)
        if not frozen.auto_report_result:
            return False
        reference = json.loads(record.task_reference)
        parent_session_id = reference["parent_session_id"]
        parent_thread_id = reference["parent_thread_id"]
        if self._dispatcher.background_result_receipt(
            parent_session_id, parent_thread_id, idempotency_key=_automatic_report_identity(intent.admission_idempotency_key),
        ) is not None:
            return False
        return self._communication.local_send_status(
            control, send_operation_id=_explicit_report_identity(intent.admission_idempotency_key),
            target_thread_id=parent_thread_id,
        ) != "adopted"

    async def _reconsider_report(self, session_id: str, operation_id: str) -> None:
        if not operation_id.startswith(_EXPLICIT_REPORT_PREFIX):
            return
        with self._open_control(session_id, read_only=True) as control:
            intent = control.get_initial_execution_intent(operation_id.removeprefix(_EXPLICIT_REPORT_PREFIX))
        await self._settle_report(intent)

    async def _settle_report(self, intent: ThreadExecutionIntent) -> None:
        try:
            await self.deliver_intent(intent)
        except Exception as error:  # noqa: BLE001 — 已知来源的交接失败按原 Thread 重试。
            self._recovery.report_failure(intent.session_id, intent.thread_id, "delegated_result", error)
        else:
            self._recovery.changed(intent.session_id, intent.thread_id)

    def _spawn(self, coroutine: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self._error = task.exception()
            logger.error("child initial execution 回报失败", exc_info=(type(self._error), self._error, self._error.__traceback__))

    async def deliver_intent(self, intent: ThreadExecutionIntent, outcome: str | None = None) -> None:
        if intent.initial_state != "running":
            return
        session_id = intent.session_id
        with self._open_control(session_id, read_only=True) as control:
            record = control.get_thread_creation_record(intent.creation_idempotency_key)
        if record.task_reference is None or record.task_seed is None:
            raise RuntimeError("delegated child 缺少冻结 parent thread address 或 task seed")
        frozen = frozen_thread_seed(record)
        if not frozen.auto_report_result:
            return
        parent_thread_id = json.loads(record.task_reference)["parent_thread_id"]
        source_id = f"subagent:{record.delegation_id}:result"
        idempotency_key = _automatic_report_identity(intent.admission_idempotency_key)
        operation_id = _explicit_report_identity(intent.admission_idempotency_key)
        # 复用通信准入锁，持久的发送或自动准入回执决定采用哪条结果。
        async with self._communication.outgoing_admission(session_id, operation_id):
            if await self._dispatcher.recover_background_result(
                session_id, parent_thread_id, idempotency_key=idempotency_key,
            ):
                return
            with self._open_control(session_id, read_only=True) as control, control.read_transaction():
                if self._communication.local_send_status(
                    control, send_operation_id=operation_id, target_thread_id=parent_thread_id,
                ) != "absent":
                    return
            if outcome is None:
                outcome = self._saver.runtime_execution_outcome(session_id, intent.thread_id, intent.execution_binding_id)
            if outcome == "unknown":
                return
            parent_execution = self._saver.execution_admission_for_job(
                session_id, thread_id=parent_thread_id, job_id=json.loads(record.task_seed)["parent_job_id"],
            )
            content, provenance = self._saver.execution_output(session_id, intent.thread_id, intent.execution_binding_id)
            completed = outcome in {"completed", "completed_empty"}
            failure = None if completed else self._terminal_failure(session_id, intent.thread_id, intent.job_id)
            display = "委派任务已结束，正在处理返回结果。" if completed else {
                "cancelled": "委派任务已取消。",
                "interrupted": "委派任务已中断。",
                "execution_lost": "委派任务的执行已丢失。",
            }.get(outcome, "委派任务失败。")
            if failure is not None:
                display = f"{display.removesuffix('。')}：{failure['message']}"
            message = internal_message_factory.build(
                kind="generated_session_result",
                control=(
                    "这是当前会话内 child thread 的执行结果。按任务结果继续处理；"
                    "按 outcome 判断任务终态，failure 存在时提供原原因。不得把空结果当作已完成。"
                ),
                sections=(PromptSection("control_context", {"outcome": outcome, "failure": failure}),
                          PromptSection("generated_session_result", content)),
                display_content=display,
                display_provenance=replace(provenance, delegation_id=record.delegation_id),
            )
            gateway_token = set_current_gateway_id(frozen.gateway_id)
            request_token = set_current_request_id(frozen.request_id)
            try:
                await observe_phase(idempotency_key, "delegation.report.before_submit", details={
                    "session_id": session_id, "thread_id": parent_thread_id, "child_execution_id": intent.execution_binding_id,
                })
                await self._dispatcher.submit_background_result(
                    session_id, parent_thread_id, message,
                    source_id=source_id, idempotency_key=idempotency_key,
                    batch=(idempotency_key if frozen.result_delivery == "queue"
                           else f"delegation:{parent_execution.execution_id}"),
                    source_execution_id=parent_execution.execution_id,
                    delivery=frozen.result_delivery,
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
