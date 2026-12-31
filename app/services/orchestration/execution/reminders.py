"""Agent execution 的 retry/reminder 规则。

本模块生成通用重试控制文本，不持有 canonical item、checkpoint 或 provider 状态。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from app.abstractions.internal_message import PreparedInternalMessage
from app.agents.tool_identity import TOOL_DISCOVERY_NAME
from app.prompting import PromptSection, internal_message_factory


def cancelled_error_reason(error: asyncio.CancelledError) -> str | None:
    """从任务取消异常中恢复结构化 scope reason。"""
    message = str(error)
    scope_prefix = "运行时 scope 已取消: reason="
    if message.startswith(scope_prefix):
        return message.removeprefix(scope_prefix) or None
    return message or None


def build_empty_response_retry_reminder(attempt: int) -> str:
    return (
        "上一轮模型响应没有产生任何用户可见的最终回复，也没有完成可继续展示的结果。"
        "这通常表示你只输出了内部推理。"
        f"请继续处理当前用户请求，这是第 {attempt} 次空响应恢复。"
        "如果需要调用工具，必须通过工具调用通道真实调用工具；"
        "如果已经有足够信息，请输出用户可见的最终回复。"
        "不要只复述计划、步骤或内部思考。"
    )


def build_missing_custom_tool_retry_reminder(
    *,
    missing_tool_names: set[str],
    attempt: int,
) -> str:
    tools_text = "、".join(sorted(missing_tool_names))
    return (
        "上一轮模型输出了最终正文，但本轮用户请求明确要求执行以下工作区扩展工具，"
        f"而这些工具还没有完成真实工具调用：{tools_text}。"
        f"这是第 {attempt} 次扩展工具调用恢复。"
        "当前请求直接提供的工具，按所附参数定义调用。"
        f"其余工具用 {TOOL_DISCOVERY_NAME} 的 tool_ids 查询完整定义，"
        "按结果给出的调用入口和参数契约执行；若结果标记 needs_read，先读取 read_path。"
        "不要只描述调用计划，不要把工具名称或 JSON 参数写成普通正文。"
        "工具返回后，最终回复只能包含用户需要看到的结果。"
    )


def internal_retry_message(
    *,
    kind: str,
    reminder: str,
    metadata: Mapping[str, object],
) -> PreparedInternalMessage:
    return internal_message_factory.build(
        kind=kind,
        control=reminder,
        sections=(PromptSection("control_context", metadata),),
        metadata=metadata,
    )



__all__ = [
    "build_empty_response_retry_reminder",
    "build_missing_custom_tool_retry_reminder",
    "cancelled_error_reason",
    "internal_retry_message",
]
