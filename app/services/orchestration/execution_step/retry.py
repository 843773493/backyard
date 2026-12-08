"""Agent step 的 retry/reminder orchestration owner。"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langgraph.types import Command, StateSnapshot

from app.abstractions.session_changes import SessionChangesRecorderProtocol
from app.core.job_event_bus import EventType
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.execution_steering import SteerPendingError
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.mapping.itemized.content_blocks import has_assistant_output
from app.services.orchestration.event_stream.contracts import (
    AgentEventSource,
    AgentEventStreamResult,
)
from app.services.orchestration.event_stream.processor import (
    process_agent_event_stream,
)
from app.services.orchestration.execution_step.reminders import (
    build_delegated_report_retry_reminder as _build_delegated_report_retry_reminder,
)
from app.services.orchestration.execution_step.reminders import (
    build_empty_response_retry_reminder as _build_empty_response_retry_reminder,
)
from app.services.orchestration.execution_step.reminders import (
    build_missing_custom_tool_retry_reminder as _build_missing_custom_tool_retry_reminder,
)
from app.services.orchestration.execution_step.reminders import (
    has_valid_delegated_report as _has_valid_delegated_report,
)
from app.services.orchestration.execution_step.reminders import (
    has_valid_session_question_reply as _has_valid_session_question_reply,
)
from app.services.orchestration.execution_step.reminders import (
    internal_retry_message,
)

EMPTY_RESPONSE_RETRY_LIMIT = 2
CUSTOM_TOOL_RESPONSE_RETRY_LIMIT = 2
DELEGATED_REPORT_RETRY_LIMIT = 2


def _unwrap_matching_tool_result(final_text: str, last_tool_result_text: str) -> str:
    """只在去除外层引号后与最后工具文本完全一致时还原工具原文。"""
    if not last_tool_result_text:
        return final_text
    stripped = final_text.strip()
    candidates: list[str] = []
    if stripped.startswith('"') and stripped.endswith('"'):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, str):
            candidates.append(parsed)
    if stripped.startswith('\\"') and stripped.endswith('\\"') and len(stripped) >= 4:
        candidates.append(stripped[2:-2])

    for candidate in candidates:
        if candidate == last_tool_result_text:
            return candidate
        if candidate.startswith('"') and candidate.endswith('"') and len(candidate) >= 2:
            inner_candidate = candidate[1:-1]
            if inner_candidate == last_tool_result_text:
                return inner_candidate
    return final_text


@dataclass(frozen=True, slots=True)
class StepAgentRetryResult:
    final_text: str
    latest_model_content_blocks: tuple[dict[str, object], ...]
    token_usage_parts: tuple[Any, ...]
    successful_tool_calls: tuple[Any, ...]
    completed_custom_tool_names: tuple[str, ...]
    stream_result: AgentEventStreamResult

    @property
    def has_final_output(self) -> bool:
        return bool(self.final_text) or has_assistant_output(self.latest_model_content_blocks)


async def run_agent_with_retries(
    *,
    agent: AgentEventSource,
    checkpointer: RolloutCheckpointSaver,
    admission: ExecutionAdmission,
    session_id: str,
    thread_id: str,
    job_id: str,
    turn_id: str | None,
    resolved_agent_id: str,
    config: dict[str, Any],
    next_input_messages: list[Any],
    extension_skill_names_resolver: Callable[[str, str], tuple[str, ...]],
    publish: Callable[[str, dict[str, Any]], Awaitable[None]],
    session_changes_service: SessionChangesRecorderProtocol,
    workspace_root: Path,
    model_timeout_seconds: float | None,
    message_stream_runtime: Any,
    turn_scope: Any,
    progress_reporter: Callable[[str], None] | None,
    requested_custom_tool_names: set[str],
    requires_delegated_report: bool,
    parent_session_id: str | None,
    delegated_report_allowed_kinds: frozenset[str],
    requires_session_question_reply: bool,
    question_source: GlobalThreadAddress | None,
    question_communication_id: str | None,
    finalize: Callable[[AgentEventStreamResult, bool], Awaitable[None]],
    resume_from_checkpoint: bool = False,
    approval_waiter: Callable[[StateSnapshot], Awaitable[Command]] | None = None,
) -> StepAgentRetryResult:
    if (admission.session_id, admission.thread_id, admission.job_id, admission.turn_id) != (session_id, thread_id, job_id, turn_id):
        raise ValueError("Agent retry 的 Session/Thread/Job/Turn 与 execution admission 不一致")

    def register_retry(*, message_id: str, kind: str, reminder: str, metadata: dict[str, object]) -> None:
        checkpointer.register_execution_source(
            admission, source_id=f"retry:{message_id}", message_id=message_id,
            message=internal_retry_message(kind=kind, reminder=reminder, metadata=metadata),
        )

    logger = logging.getLogger(__name__)

    logger.info(
        "[agent_execution_service] agent runtime ready: job_id=%s",
        job_id,
    )
    if progress_reporter is not None:
        progress_reporter("agent_runtime_ready")
    logger.info(
        "[agent_execution_service] agent loop ready: job_id=%s",
        job_id,
    )
    if progress_reporter is not None:
        progress_reporter("agent_loop_ready")
    empty_response_retries = 0
    custom_tool_response_retries = 0
    delegated_report_retries = 0
    turn_token_usage_parts: list[Any] = []
    successful_tool_calls: list[Any] = []
    completed_custom_tool_names: set[str] = set()
    while True:
        stream_result = await process_agent_event_stream(
            agent=agent,
            input_payload=None if resume_from_checkpoint else {"messages": next_input_messages},
            config=config,
            session_id=session_id,
            thread_id=thread_id,
            job_id=job_id,
            turn_id=turn_id,
            agent_id=resolved_agent_id,
            extension_skill_names_resolver=extension_skill_names_resolver,
            publish=publish,
            session_changes_service=session_changes_service,
            workspace_root=workspace_root,
            message_stream_runtime=message_stream_runtime,
            cancellation_signal=(
                turn_scope.cancellation_signal if turn_scope is not None else None
            ),
            execution_scope=turn_scope,
            model_timeout_seconds=model_timeout_seconds,
            progress_reporter=progress_reporter,
            approval_waiter=approval_waiter,
        )
        resume_from_checkpoint = False
        config["configurable"].pop("checkpoint_id", None)
        turn_token_usage_parts.append(stream_result.token_usage)
        final_text = stream_result.final_text
        successful_tool_calls.extend(stream_result.successful_tool_calls)
        completed_custom_tool_names.update(stream_result.completed_custom_tool_names)
        final_text = _unwrap_matching_tool_result(
            final_text,
            stream_result.last_tool_result_text,
        )
        normalized_final_text = message_stream_runtime.normalized_final_text()
        if (
            normalized_final_text.strip()
            and stream_result.final_text.strip()
            and normalized_final_text.strip() != stream_result.final_text.strip()
        ):
            logger.warning(
                "消息流规范化文本与 AgentLoop 最终聚合文本不一致: "
                "job_id=%s model_call_id=%s normalized_length=%s "
                "aggregated_length=%s",
                job_id,
                message_stream_runtime.current_model_call_id,
                len(normalized_final_text),
                len(stream_result.final_text),
            )
        latest_model_content_blocks = stream_result.latest_model_content_blocks
        has_final_output = bool(final_text) or has_assistant_output(latest_model_content_blocks)
        missing_custom_tool_names = (
            requested_custom_tool_names - completed_custom_tool_names
        )
        missing_delegated_report = (
            requires_delegated_report
            and not _has_valid_delegated_report(
                successful_tool_calls,
                parent_session_id=parent_session_id,
                allowed_kinds=delegated_report_allowed_kinds,
            )
        )
        missing_session_question_reply = (
            requires_session_question_reply
            and not _has_valid_session_question_reply(
                successful_tool_calls,
                communication_id=question_communication_id,
            )
        )
        validation_succeeded = bool(
            has_final_output
            and not missing_custom_tool_names
            and not missing_delegated_report
            and not missing_session_question_reply
        )
        await message_stream_runtime.complete_model(
            outcome=("accepted" if validation_succeeded else "validation_failed"),
            reason=(None if validation_succeeded else "AgentLoop 最终业务校验未通过"),
        )
        if validation_succeeded:
            try:
                await finalize(stream_result, has_final_output)
            except SteerPendingError:
                # 最终校验后仍可接受补充；原成功调用保留为中间结果，不重置业务重试预算。
                next_input_messages = []
                continue
            break
        await message_stream_runtime.retrying("AgentLoop 最终业务校验未通过")
        if has_final_output and missing_custom_tool_names:
            custom_tool_response_retries += 1
            if custom_tool_response_retries > CUSTOM_TOOL_RESPONSE_RETRY_LIMIT:
                raise RuntimeError(
                    "Agent 返回了最终文本，但没有执行用户请求中的自定义扩展工具。"
                    f" session_id={session_id} job_id={job_id} "
                    f"missing_tools={sorted(missing_custom_tool_names)} "
                    f"retry_limit={CUSTOM_TOOL_RESPONSE_RETRY_LIMIT}"
                )

            reminder = _build_missing_custom_tool_retry_reminder(
                missing_tool_names=missing_custom_tool_names,
                attempt=custom_tool_response_retries,
            )
            logger.warning(
                "[agent_execution_service] custom tool requested but not executed, retrying: "
                "job_id=%s missing_tools=%s attempt=%s",
                job_id,
                sorted(missing_custom_tool_names),
                custom_tool_response_retries,
            )
            await publish(
                EventType.AGENT_START,
                {
                    "message": "模型没有执行用户请求中的扩展工具，继续请求真实工具调用",
                    "agent_id": resolved_agent_id,
                },
            )
            register_retry(
                message_id=f"{job_id}:missing_custom_tool_retry:{custom_tool_response_retries}",
                kind="missing_custom_tool_retry",
                reminder=reminder,
                metadata={
                    "source": "missing_custom_tool_retry",
                    "attempt": custom_tool_response_retries,
                    "missing_tools": sorted(missing_custom_tool_names),
                },
            )
            next_input_messages = []
            continue

        if has_final_output and missing_delegated_report:
            delegated_report_retries += 1
            if delegated_report_retries > DELEGATED_REPORT_RETRY_LIMIT:
                raise RuntimeError(
                    "委派子 Agent 返回了普通最终文本，但没有通过 "
                    "send_message_to_session 向父会话报告。"
                    f" session_id={session_id} job_id={job_id} "
                    f"parent_session_id={parent_session_id} "
                    f"retry_limit={DELEGATED_REPORT_RETRY_LIMIT}"
                )
            reminder = _build_delegated_report_retry_reminder(
                parent_session_id=parent_session_id,
                attempt=delegated_report_retries,
                allow_progress="progress" in delegated_report_allowed_kinds,
            )
            await publish(
                EventType.AGENT_START,
                {
                    "message": "委派子 Agent 未通过会话工具报告，继续请求真实工具调用",
                    "agent_id": resolved_agent_id,
                },
            )
            register_retry(
                message_id=(
                    f"{job_id}:delegated_report_retry:{delegated_report_retries}"
                ),
                kind="delegated_report_retry",
                reminder=reminder,
                metadata={
                    "source": "delegated_report_retry",
                    "attempt": delegated_report_retries,
                    "parent_session_id": parent_session_id,
                },
            )
            next_input_messages = []
            continue

        if has_final_output and missing_session_question_reply:
            if question_source is None:
                raise RuntimeError("跨会话回复缺少受信 source 地址")
            question_target_ref = session_resource_uri(question_source.workspace_id, question_source.session_id)
            delegated_report_retries += 1
            if delegated_report_retries > DELEGATED_REPORT_RETRY_LIMIT:
                raise RuntimeError(
                    "Agent 收到跨会话问题后返回了普通文本，但没有通过 "
                    "send_message_to_session 定向回复。"
                    f" session_id={session_id} job_id={job_id} "
                    f"source={question_source} "
                    f"communication_id={question_communication_id} "
                    f"retry_limit={DELEGATED_REPORT_RETRY_LIMIT}"
                )
            reminder = (
                "你正在回答另一个 Agent 的跨会话问题，普通最终文本不会送达提问方。"
                "必须调用 send_message_to_session："
                f"target_session_id={question_target_ref}，"
                "kind=reply，"
                f"reply_to_communication_id={question_communication_id}。"
                f"这是第 {delegated_report_retries} 次通信恢复。"
            )
            await publish(
                EventType.AGENT_START,
                {
                    "message": "跨会话问题未通过会话工具回复，继续请求真实工具调用",
                    "agent_id": resolved_agent_id,
                },
            )
            register_retry(
                message_id=(
                    f"{job_id}:session_question_reply_retry:"
                    f"{delegated_report_retries}"
                ),
                kind="session_question_reply_retry",
                reminder=reminder,
                metadata={
                    "source": "session_question_reply_retry",
                    "attempt": delegated_report_retries,
                    "source_address": {"gateway_id": question_source.gateway_id, "workspace_id": question_source.workspace_id, "session_id": question_source.session_id, "thread_id": question_source.thread_id},
                    "communication_id": question_communication_id,
                },
            )
            next_input_messages = []
            continue

        empty_response_retries += 1
        if empty_response_retries > EMPTY_RESPONSE_RETRY_LIMIT:
            raise RuntimeError(
                "Agent 连续返回空的用户可见回复。"
                f" session_id={session_id} job_id={job_id} "
                f"retry_limit={EMPTY_RESPONSE_RETRY_LIMIT}"
            )

        reminder = _build_empty_response_retry_reminder(empty_response_retries)
        logger.warning(
            "[agent_execution_service] empty visible response, retrying: "
            "job_id=%s attempt=%s",
            job_id,
            empty_response_retries,
        )
        await publish(
            EventType.AGENT_START,
            {
                "message": "模型只返回了内部推理，继续请求工具调用或最终回复",
                "agent_id": resolved_agent_id,
            },
        )
        register_retry(
            message_id=f"{job_id}:empty_response_retry:{empty_response_retries}",
            kind="empty_response_retry",
            reminder=reminder,
            metadata={
                "source": "empty_response_retry",
                "attempt": empty_response_retries,
            },
        )
        next_input_messages = []

    return StepAgentRetryResult(
        final_text=final_text,
        latest_model_content_blocks=latest_model_content_blocks,
        token_usage_parts=tuple(turn_token_usage_parts),
        successful_tool_calls=tuple(successful_tool_calls),
        completed_custom_tool_names=tuple(sorted(completed_custom_tool_names)),
        stream_result=stream_result,
    )


__all__ = ["StepAgentRetryResult", "run_agent_with_retries"]
from app.services.business.communication.addresses import GlobalThreadAddress
from app.services.business.session_context_query.resources import session_resource_uri
