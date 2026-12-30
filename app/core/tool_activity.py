"""工具实际绑定处生成安全展示值，模型输入和授权不消费这些字段。"""

from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

import regex
from backyard_plugin_sdk.tool_ui import (
    ProgramCategory,
    ProgramSummary,
    ToolActivityUi,
    ToolCallUi,
    ToolUi,
)

from app.core.path_utils import current_workspace_root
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


def project_tool_ui(metadata: object, arguments: object) -> ToolCallUi | None:
    if not isinstance(metadata, Mapping) or metadata.get("ui") is None:
        return None
    activity = ToolUi.model_validate(metadata["ui"]).activity
    if activity is None:
        return None
    return ToolCallUi(activity=ToolActivityUi(
        category=activity.category, running=activity.running,
        target=_target(activity.category, activity.target_field, arguments),
    ))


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


def result_ui(ui: ToolCallUi | None, calls: list[dict] | None) -> ToolCallUi | None:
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
    return ToolCallUi(activity=ui.activity if ui else ToolActivityUi(category="program"), program=ProgramSummary(
        states=dict(states), categories=[ProgramCategory(category=key, count=count, first=first[key])
                                         for key, count in counts.items()],
    ))
