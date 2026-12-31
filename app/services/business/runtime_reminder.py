"""执行期间 runtime reminder 的 source lifecycle producer。

提醒是 runtime source，不是 LangGraph message checkpoint。该模块只构造稳定的
``ApplySourceLifecycleDecision``，由唯一 Saver/ContextStore owner 写入
``runtime_notice`` pending item；本模块不读取或改写 checkpoint。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import datetime

from app.domain.itemized.mutation_intents import (
    ApplySourceLifecycleDecision,
    MutationIntentOwner,
)
from app.prompting import internal_message_factory


def build_user_interrupt_reminder(
    *,
    phase: str,
    active_tool_name: str | None,
    interrupted_at: datetime | str,
) -> str:
    if isinstance(interrupted_at, datetime):
        interrupted_at_text = interrupted_at.isoformat()
    else:
        interrupted_at_text = interrupted_at

    if phase == "tool" and active_tool_name:
        return (
            f"用户在你调用工具（{active_tool_name}）的过程中于 {interrupted_at_text} 主动取消。"
            "当前工具调用已被取消，请停止当前操作，根据已有信息回应用户最新请求。"
        )
    return (
        f"用户在文本生成过程中于 {interrupted_at_text} 主动取消。"
        "请停止当前输出，根据已有信息回应用户最新请求。"
    )


def _revision(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _event_identity(
    *,
    session_id: str,
    checkpoint_source: str,
    response_metadata: Mapping[str, object],
    explicit: str | None,
) -> str:
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit:
            raise ValueError("checkpoint reminder event_identity 必须是非空字符串")
        return explicit
    for key in (
        "checkpoint_event_id",
        "execution_id",
        "turn_id",
        "interrupt_request_id",
        "job_id",
        "tool_invocation_id",
    ):
        value = response_metadata.get(key)
        if isinstance(value, str) and value:
            return value
    raise ValueError(f"checkpoint reminder 缺少真实 event identity: session_id={session_id} source={checkpoint_source}")


def build_runtime_reminder_decision(
    *,
    session_id: str,
    thread_id: str,
    reminder: str,
    response_metadata: Mapping[str, object],
    checkpoint_source: str,
    event_identity: str | None = None,
    execution_id: str,
) -> ApplySourceLifecycleDecision:
    """冻结提醒；普通提交和内部中断共用同一 source intent。"""
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("checkpoint reminder session_id 必须是非空字符串")
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("checkpoint reminder thread_id 必须是非空字符串")
    if not isinstance(reminder, str):
        raise TypeError("checkpoint reminder reminder 必须是字符串")
    if not isinstance(response_metadata, Mapping):
        raise TypeError("checkpoint reminder response_metadata 必须是 object")
    if not isinstance(checkpoint_source, str) or not checkpoint_source:
        raise ValueError("checkpoint reminder checkpoint_source 必须是非空字符串")

    prepared = internal_message_factory.build(
        kind="checkpoint_reminder",
        control=reminder,
        metadata={
            **dict(response_metadata),
            "checkpoint_source": checkpoint_source,
        },
    )
    identity = _event_identity(
        session_id=session_id,
        checkpoint_source=checkpoint_source,
        response_metadata=response_metadata,
        explicit=event_identity,
    )
    source_id = f"checkpoint:{checkpoint_source}:{identity}"
    revision = _revision(prepared.content)
    return ApplySourceLifecycleDecision(
        owner=MutationIntentOwner(
            session_id=session_id,
            thread_id=thread_id,
        ),
        source_id=source_id,
        source_kind="checkpoint_reminder",
        name=checkpoint_source,
        decision_kind="observe_pending",
        revision=revision,
        pending_only=True,
        content=prepared.content,
        # reminder 的 item identity 绑定稳定事件，而不是正文 revision。这样
        # 同一事件重试时复用同一个 immutable item；若正文真的变化，owner 会
        # 以 identity/content 冲突显式拒绝，而不是悄悄追加第二条提醒。
        item_id=f"item-{source_id}",
        execution_id=execution_id,
        extensions={"backyard.checkpoint.annotations": {
            "extension_version": "1", "protection": "public",
            "value": dict(prepared.metadata),
        }},
    )


def execution_lost_reminder(session_id: str, thread_id: str, execution_id: str) -> ApplySourceLifecycleDecision:
    """只在原执行终态事务中冻结，不从重启时的时钟或工具状态重建。"""
    return build_runtime_reminder_decision(
        session_id=session_id, thread_id=thread_id, execution_id=execution_id,
        checkpoint_source="execution_lost", event_identity=execution_id,
        response_metadata={"source": "execution_lost", "execution_id": execution_id},
        reminder="上一次执行异常中止。已保存的历史可能缺少部分模型输出、工具调用或结果。"
                 "某些操作可能已经生效。请保留已确认的结果，继续相关工作前先核实实际状态，"
                 "避免重复执行可能产生副作用的操作。",
    )


def submit_runtime_reminder(
    *, checkpointer: object, session_id: str, thread_id: str, reminder: str,
    response_metadata: Mapping[str, object], checkpoint_source: str,
    event_identity: str | None = None, execution_id: str,
) -> bool:
    """向唯一 source intent owner 提交一次 pending runtime reminder。"""
    decision = build_runtime_reminder_decision(
        session_id=session_id, thread_id=thread_id, reminder=reminder,
        response_metadata=response_metadata, checkpoint_source=checkpoint_source,
        event_identity=event_identity, execution_id=execution_id,
    )
    consume = getattr(checkpointer, "submit_execution_pending_source", None)
    if not callable(consume):
        raise TypeError(
            "checkpoint reminder owner 缺少 submit_execution_pending_source 端口"
        )
    consume(decision)
    return True


def submit_execution_interruption_reminder(
    *,
    checkpointer: object | None,
    session_id: str,
    thread_id: str,
    active_tool_name: str | None,
    checkpoint_source: str = "interrupt",
    event_identity: str,
    execution_id: str,
) -> None:
    """用户中断或执行超时时提交 pending runtime reminder。执行丢失由终态事务提交。

    半成品 assistant 文本由 stream/canonical producer 独立收敛；本函数只负责
    reminder source，避免把半成品 assistant 与 reminder 拼成第二份 checkpoint
    history。
    """
    if checkpointer is None:
        raise RuntimeError("任务取消时无法提交 runtime reminder：owner 未配置")

    phase = "tool" if active_tool_name else "text"
    interrupted_at = f"执行事件 {event_identity}"
    if checkpoint_source == "interrupt":
        reminder = build_user_interrupt_reminder(
            phase=phase,
            active_tool_name=active_tool_name,
            interrupted_at=interrupted_at,
        )
    else:
        reason = {
            "job_startup_timeout": "启动超时",
            "job_timeout": "长时间没有真实进展",
            "scope_deadline_exceeded": "达到执行时限",
            "tool_dispatch_timeout": "工具分派超时",
        }.get(checkpoint_source)
        if reason is None:
            raise ValueError(f"不支持的中断提醒来源: {checkpoint_source}")
        reminder = (
            f"AgentLoop 在 {interrupted_at} 因{reason}而停止。"
            "请保留此前已完成的工具结果，根据最新用户请求继续或明确报告失败。"
        )
    submit_runtime_reminder(
        checkpointer=checkpointer,
        session_id=session_id,
        thread_id=thread_id,
        reminder=reminder,
        response_metadata={
            "phase": phase,
            "tool_name": active_tool_name,
            "source": checkpoint_source,
        },
        checkpoint_source=checkpoint_source,
        event_identity=event_identity,
        execution_id=execution_id,
    )


__all__ = [
    "build_runtime_reminder_decision",
    "build_user_interrupt_reminder",
    "execution_lost_reminder",
    "submit_execution_interruption_reminder",
    "submit_runtime_reminder",
]
