"""执行结论来自工具框架或 owner 的回执。业务正文只作为数据交付。"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal

from langchain_core.messages import ToolMessage
from langgraph.types import Command

from app.abstractions.turn_terminal_status import failure_result, program_result
from app.schemas.internal_v2.mcp import McpInvocationReceipt


@dataclass(frozen=True, slots=True)
class ToolFailure:
    """业务工具通过 content_and_artifact 提供的执行证据，不从成功正文推测。"""

    code: str
    message: str
    partial: bool = False


@dataclass(frozen=True, slots=True)
class ProgramReport:
    calls: list[dict]
    error: str | None = None


class ToolPolicyDenied(Exception):
    """仅由工具执行策略生成，业务拒绝和未知回执保留各自的结论。"""

    def __init__(self, target: str | None, *, outside_scope: bool = False) -> None:
        label = f"工具 {target!r}" if target else "该工具"
        super().__init__(f"{label} 不在本次执行的授权范围内" if outside_scope else f"{label} 已被策略禁用（当前 Agent）")

    def message(self, name: str, call_id: str) -> ToolMessage:
        return ToolMessage(name=name, tool_call_id=call_id, content=str(self), status="error",
                           artifact={"non_execution_reason": "policy_denied"},
                           response_metadata={"error_code": "permission_denied"})


def require_tool_permissions(allowed: Callable[[str], bool], *targets: str) -> None:
    for target in targets:
        if not allowed(target):
            raise ToolPolicyDenied(target)


def serialize_tool_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def extract_tool_result_text(output: object) -> str:
    return serialize_tool_value(getattr(output, "content", output))


def tool_output_status(output: object) -> Literal["success", "error"]:
    if isinstance(getattr(output, "artifact", None), ToolFailure):
        return "error"
    return "error" if getattr(output, "status", None) == "error" else "success"


def _public_value(content: object) -> object:
    if isinstance(content, list):
        return [
            {"type": block.get("type"), "omitted": True}
            if isinstance(block, Mapping) and block.get("type") not in {"text", "output_text"}
            else block for block in content
        ]
    if isinstance(content, str) and (content.startswith(("{", "[")) or content == "null"):
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            pass
    return content


def tool_result(message: ToolMessage) -> dict:
    artifact = message.artifact
    if isinstance(artifact, ProgramReport):
        return program_result(artifact.calls, json.loads(message.content), artifact.error)
    value = _public_value(message.content)
    if isinstance(artifact, ToolFailure):
        return failure_result(artifact.code, artifact.message, value, partial=artifact.partial)
    if isinstance(artifact, Mapping) and isinstance(report := artifact.get("original_tool_artifact"), ProgramReport):
        # 编排只裁剪选取的正文，执行结论和子调用摘要不能被裁剪替换。
        return program_result(report.calls, value, report.error)
    if message.status != "error":
        return {"status": "success", "result": value}
    if McpInvocationReceipt.from_artifact(artifact) is not None:
        return failure_result("tool_outcome_unknown", "MCP 回执缺失，请核查原连接和操作，不要重发。", value)
    if isinstance(artifact, Mapping) and artifact.get("non_execution_reason") == "policy_denied":
        return failure_result("permission_denied", str(value))
    if isinstance(artifact, Mapping) and artifact.get("non_execution_reason") == "plugin_denied":
        return failure_result("permission_denied", str(value)[:512], value)
    # 只有框架已判失败时才提取错误详情。成功查询的同名字段不参与判定。
    data = value if isinstance(value, Mapping) else {}
    detail = data.get("error")
    details = detail if isinstance(detail, Mapping) else data
    code = details.get("code") or message.response_metadata.get("error_code") or "tool_error"
    reason = details.get("message") or detail or data.get("explanation") or str(value)[:512] or "工具执行失败，请检查参数和原操作。"
    partial = False
    if message.name in {"write_file", "edit_file", "apply_patch"} or message.response_metadata.get("file_receipt"):
        partial = data.get("effect") == "partial" or any(file["state"] == "published" for file in data.get("files", ()))
        if data.get("effect") == "unknown" or any(file["state"] == "unknown" for file in data.get("files", ())):
            code = "tool_outcome_unknown"
    if data.get("outcome") == "unknown" or data.get("submission") == "unknown" or message.response_metadata.get("error_code") == "tool_outcome_unknown":
        code = "tool_outcome_unknown"
    if code == "tool_outcome_unknown":
        reason = f"{reason} 请核查原操作，不要重发。"
    return failure_result(str(code), str(reason), value, partial=partial)


def model_tool_message(message: ToolMessage) -> ToolMessage:
    result = tool_result(message)
    content = message.content
    if isinstance(content, list) and content:
        # 保留多模态原块，JSON 不携带第二份媒体。
        text = serialize_tool_value({**result, "result": None})
        text = [{"type": "text", "text": text}, *content]
    else:
        text = serialize_tool_value(result)
    artifact = message.artifact
    if isinstance(artifact, (ToolFailure, ProgramReport)):
        artifact = None
    elif isinstance(artifact, dict) and isinstance(artifact.get("original_tool_artifact"), ProgramReport):
        artifact = {key: value for key, value in artifact.items() if key != "original_tool_artifact"}
    code = result.get("error", {}).get("code")
    return message.model_copy(update={
        "content": text, "status": "success" if result["status"] == "success" else "error",
        "artifact": artifact,
        "response_metadata": {**message.response_metadata, "error_code": code,
                              **({"tool_outcome": "unknown", "execution_confirmed": False}
                                 if code == "tool_outcome_unknown" else {})},
    })


def model_tool_output(output: ToolMessage | Command | list) -> ToolMessage | Command | list:
    if isinstance(output, list):
        return [model_tool_output(item) for item in output]
    if isinstance(output, ToolMessage):
        return model_tool_message(output)
    if isinstance(output, Command) and isinstance(output.update, dict) and "messages" in output.update:
        return replace(output, update={**output.update, "messages": [
            model_tool_message(item) if isinstance(item, ToolMessage) else item for item in output.update["messages"]
        ]})
    return output
