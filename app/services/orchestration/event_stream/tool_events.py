"""工具结束事件的执行状态、可信引用和文件变更收口输入。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, NotRequired, TypedDict

from langchain_core.messages import ToolMessage
from langgraph.types import Command

from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.services.orchestration.event_stream.contracts import ToolEventDisplayContext

FILE_EDIT_TOOL_NAMES = {"write_file", "edit_file", "apply_patch"}
SUBAGENT_TOOL_NAMES = frozenset({"task"})


def normalize_tool_args(value: object) -> dict[str, Any]:
    """将事件中的工具输入转为展示字典，工具 schema 校验由执行入口负责。"""
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    return {"input": value}


class ResourceActivityBinding(TypedDict):
    """由实际资源 owner 附带到工具事件的已确认资源身份。"""

    resource_id: str
    resource_kind: NotRequired[str]


def resource_activity_binding_from_metadata(
    metadata: object,
) -> ResourceActivityBinding | None:
    """解析 typed owner event；绝不从工具参数猜测资源。"""
    if not isinstance(metadata, Mapping) or "resource_activity" not in metadata:
        return None
    raw_binding = metadata["resource_activity"]
    if not isinstance(raw_binding, Mapping):
        raise TypeError("resource_activity 必须是对象")
    unknown = set(raw_binding) - {"resource_id", "resource_kind"}
    if unknown:
        raise TypeError(f"resource_activity 含未知字段: {sorted(unknown)}")
    resource_id = raw_binding.get("resource_id")
    if not isinstance(resource_id, str) or not resource_id.strip():
        raise TypeError("resource_activity.resource_id 必须是非空字符串")
    binding = ResourceActivityBinding(resource_id=resource_id.strip())
    if "resource_kind" in raw_binding:
        kind = raw_binding["resource_kind"]
        if not isinstance(kind, str) or not kind.strip():
            raise TypeError("resource_activity.resource_kind 必须是非空字符串")
        binding["resource_kind"] = kind.strip()
    return binding


def tool_message_from_output(
    output: object,
    *,
    execution_id: str,
    tool_name: str,
) -> ToolMessage:
    if isinstance(output, ToolMessage):
        return output
    if isinstance(output, Command):
        update = output.update
        messages = update.get("messages") if isinstance(update, Mapping) else None
        if isinstance(messages, Sequence) and not isinstance(
            messages, (str, bytes, bytearray)
        ):
            tool_messages = [
                message for message in messages if isinstance(message, ToolMessage)
            ]
            if len(tool_messages) == 1:
                return tool_messages[0]
            raise TypeError(
                "工具结束事件的 Command 必须包含且只包含一个 ToolMessage: "
                f"execution_id={execution_id} tool={tool_name} "
                f"tool_message_count={len(tool_messages)}"
            )
    raise TypeError(
        "工具结束事件必须返回带 tool_call_id 的 ToolMessage，或包含该消息的 Command: "
        f"execution_id={execution_id} tool={tool_name} "
        f"output_type={type(output).__name__}"
    )


def published_file_paths(tool_name: str, result_text: str) -> list[str]:
    if tool_name not in FILE_EDIT_TOOL_NAMES:
        return []
    try:
        result = json.loads(result_text)
    except json.JSONDecodeError:
        # 工具输入校验失败等框架回执不携带文件效果。
        return []
    return [
        item["path"] for item in result.get("files", [])
        if item["state"] == "published"
    ] if isinstance(result, dict) else []


def build_tool_display_context(
    *,
    raw_tool_name: str,
    raw_tool_args: dict[str, Any],
) -> ToolEventDisplayContext:
    if raw_tool_name == EXTENSION_TOOL_INVOKER_NAME:
        target_tool_name = raw_tool_args.get("tool_name")
        if isinstance(target_tool_name, str) and target_tool_name.strip():
            return ToolEventDisplayContext(
                tool_name=target_tool_name.strip(),
                tool_args=normalize_tool_args(raw_tool_args.get("arguments")),
                invocation_tool_name=raw_tool_name,
            )

    return ToolEventDisplayContext(
        tool_name=raw_tool_name,
        tool_args=raw_tool_args,
        invocation_tool_name=None,
    )


def activity_result_detail(
    result_text: str,
    *,
    tool_name: str,
    agent_id: str,
    failed: bool = False,
) -> dict[str, object]:
    """从工具结果提取已允许进入 Activity detail 的最小事实。"""
    detail: dict[str, object] = {
        "phase": "failed" if failed else "completed",
        "agent_id": agent_id,
    }
    try:
        parsed = json.loads(result_text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, Mapping):
        code = parsed.get("code")
        if isinstance(code, str) and code:
            detail["code"] = code
        retryable = parsed.get("retryable")
        if isinstance(retryable, bool):
            detail["retryable"] = retryable
        recovery = parsed.get("recovery")
        if isinstance(recovery, str) and recovery:
            detail["recovery"] = recovery
        timeout_ms = parsed.get("timeoutMs")
        if (
            isinstance(timeout_ms, int)
            and not isinstance(timeout_ms, bool)
            and timeout_ms > 0
        ):
            detail["timeout_ms"] = timeout_ms
    if tool_name in SUBAGENT_TOOL_NAMES and isinstance(parsed, Mapping):
        child_thread_id = parsed.get("child_thread_id")
        if isinstance(child_thread_id, str) and child_thread_id:
            detail["child_turn_id"] = child_thread_id
    return detail
