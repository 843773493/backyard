"""工具实际绑定处生成安全展示值，模型输入和授权不消费这些字段。"""

import json
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

import regex
from backyard_plugin_sdk.tool_ui import (
    DownloadAction,
    McpRegistrationAction,
    ProgramCategory,
    ProgramSummary,
    TerminalAction,
    ToolActivityUi,
    ToolCallUi,
    ToolUi,
)
from pydantic import Field

from app.core.path_utils import current_workspace_root
from app.core.resource_uri import ResourceUriGrammarError, parse_resource_uri
from app.core.secret_values import looks_like_secret_value

_FIELDS = {
    "read": {"path", "file_path"}, "write": {"file_path", "path"}, "edit": {"file_path", "path"},
    "glob": {"pattern", "path"}, "grep": {"pattern"}, "discovery": {"query"},
    "command": {"cmd"}, "navigate": {"url"},
}


def _target(category: str | None, field: str | None, arguments: object) -> str | None:
    if not isinstance(arguments, Mapping) or field not in _FIELDS.get(category, ()):
        return None
    value = arguments.get(field)
    if not isinstance(value, str) or not value or len(value) > 4096 or regex.search(r"[\p{Cs}\p{Cc}\p{Zl}\p{Zp}]", value):
        return None
    if field == "url":
        try:
            url = urlsplit(value)
            if url.scheme not in {"http", "https"} or not url.hostname:
                return None
            value = url.hostname
        except ValueError:
            return None
    if field == "cmd" and not regex.fullmatch(r"(?:git status|pwd|ls|dir|Get-Location)", value):
        return None
    if field in {"path", "file_path"}:
        path = Path(value)
        if "?" in value or ".." in value.replace("\\", "/").split("/") or value.startswith("\\"):
            return None
        if path.is_absolute():
            root = current_workspace_root()
            if root is None or not path.is_relative_to(root):
                return None
            value = path.relative_to(root).as_posix()
    if field != "cmd" and not regex.fullmatch(r"[\p{L}\p{N}\p{M}\p{So}\p{Sk} _./\\*?+\-\u200d]+", value):
        return None
    if looks_like_secret_value(value) or regex.search(
        r"(?i)bearer|authorization|password|secret|token|api[ _-]?key|private[ _-]?key|[a-z0-9_-]{40,}", value,
    ):
        return None
    value = " ".join(value.split())
    clusters = regex.findall(r"\X", value)
    if len(clusters) <= 160 and len(value.encode()) <= 512:
        return value or None
    parts = []
    size = 3
    for cluster in clusters[:159]:
        size += len(cluster.encode())
        if size > 512:
            break
        parts.append(cluster)
    return "".join(parts) + "…" if parts else None


class _BoundUi(ToolCallUi):
    # 仅宿主工具工厂指定；不接受插件清单或模型参数指定，不进入任何序列化结果。
    receipt: str = Field(exclude=True)


def project_tool_ui(metadata: object, arguments: object) -> ToolCallUi | None:
    if not isinstance(metadata, Mapping):
        return None
    receipt = metadata.get("backyard_receipt")
    if not receipt and not metadata.get("ui"):
        return None
    declaration = ToolUi.model_validate(metadata.get("ui") or {})
    activity = declaration.activity
    projected = ToolActivityUi(
        category=activity.category, running=activity.running,
        target=_target(activity.category, activity.target_field, arguments),
    ) if activity else None
    if receipt:
        return _BoundUi(receipt=receipt, presentation=declaration.presentation, activity=projected)
    return ToolCallUi(presentation=declaration.presentation, activity=projected)


def json_record(value: object) -> dict:
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def result_record(value: object) -> dict:
    """只读取最外一层统一回执。截断、非对象和失败文本不产生操作。"""
    value = json_record(value)
    if value.get("status") == "success" and "result" in value:
        value = value["result"]
    return value if isinstance(value, dict) else {}


def _resource_action(kind: str, value: object, *, failed: bool) -> dict:
    if failed:
        # 非零退出仍有已结算的终端资源。未执行、取消和结果未知均无此凭据。
        if kind not in {"command", "input"}:
            return {}
        result = json_record(value)
        if "result" in result:
            if json_record(result.get("error")).get("code") != "command_failed":
                return {}
            result = json_record(result["result"])
        if type(result.get("exit_code")) is not int or result["exit_code"] == 0:
            return {}
    else:
        result = result_record(value)
    if kind in {"command", "input"}:
        uri = result.get("uri")
        if not isinstance(uri, str):
            return {}
        try:
            target = parse_resource_uri(uri)
        except ResourceUriGrammarError:
            return {}
        if target.kind == "terminal" and target.gateway_authority:
            return {"terminal": TerminalAction(
                resource_id=target.tail_segments[0],
                single_command=kind == "command" or result.get("status") == "running" or type(result.get("exit_code")) is int,
            )}
    elif kind == "download" and result.get("state") == "awaiting_user_confirmation":
        return {"download": DownloadAction.model_validate(result["download"])}
    elif kind == "mcp" and result.get("authorization_layer") == "server":
        registration = result.get("registration")
        target = result.get("target")
        if (isinstance(registration, dict) and registration.get("action") in ("register", "edit", "stop")
                and registration.get("registration_id") and isinstance(target, dict) and target.get("gateway_id")):
            return {"mcp": McpRegistrationAction(
                gateway_id=target["gateway_id"], workspace_id=target["workspace_id"],
                server_id=registration["server_id"], registration_id=registration["registration_id"],
                display_name=registration["display_name"], persistent=registration["persistent"],
            )}
    return {}


def retained_ui(ui: ToolCallUi | None) -> dict | None:
    if not ui:
        return None
    result = ui.model_dump(mode="json", exclude_none=True, exclude={"activity": {"running"}})
    if not result.get("activity"):
        result.pop("activity", None)
    return result or None


def subcall_state(call: dict) -> str:
    if call["status"] == "success":
        return "succeeded"
    if call["status"] == "partial" and call.get("error", {}).get("code") != "tool_outcome_unknown":
        return "partial"
    return {"tool_outcome_unknown": "unknown", "aborted": "cancelled", "aborted_before_dispatch": "not_started",
            "tool_not_started": "not_started", "tool_not_found": "not_started", "permission_denied": "not_started",
            "invalid_arguments": "not_started"}.get(call.get("error", {}).get("code"), "failed")


def result_ui(
    ui: ToolCallUi | None, calls: list[dict] | None, *, result: object = None, failed: bool = False,
) -> ToolCallUi | None:
    if isinstance(ui, _BoundUi):
        action = _resource_action(ui.receipt, result, failed=failed)
        ui = ToolCallUi(activity=ui.activity, presentation=ui.presentation, **action)
    if not calls:
        return ui
    states = Counter()
    counts = Counter()
    first = {}
    for call in calls:
        state = subcall_state(call)
        states[state] += 1
        if state == "succeeded":
            category = call.get("ui", {}).get("activity", {}).get("category") or "tool"
            counts[category] += 1
            first[category] = min(first.get(category, call["sequence"]), call["sequence"])
    return ToolCallUi(presentation="program", activity=ui.activity if ui else ToolActivityUi(category="program"), program=ProgramSummary(
        states=dict(states), categories=[ProgramCategory(category=key, count=count, first=first[key])
                                         for key, count in counts.items()],
    ))
