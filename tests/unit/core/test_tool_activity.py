"""工具摘要只消费允许展示的字段，子项计数使用实际回执。"""

import pytest
import regex
from pydantic import ValidationError

from app.core.path_utils import workspace_context
from app.core.tool_activity import project_tool_ui, result_ui, retained_ui


def _ui(category, field, value):
    return project_tool_ui({"ui": {"activity": {
        "category": category, "target_field": field, "running": {"zh-cn": "处理中", "en": "Processing"},
    }}}, {field: value, "content": "secret"})


@pytest.mark.parametrize(("kind", "field", "value", "expected"), [
    ("command", "cmd", "git status", "git status"),
    ("command", "cmd", "git status\npwd", None),
    ("command", "cmd", "git status && cat .env", None),
    ("command", "cmd", "TOKEN=abc pwd", None),
    ("command", "cmd", "python -c 'print(1)'", None),
    ("navigate", "url", "https://user:password@example.org/x?secret=y#fragment", "example.org"),
    ("navigate", "url", "https://[bad", None),
    ("navigate", "url", "javascript:bad", None),
    ("read", "path", "../private", None),
    ("read", "path", "foo/../../hidden", None),
    ("read", "path", "foo?apikey=secret", None),
    ("read", "path", "test\u202eexe", None),
    ("edit", "file_path", "src/代码.py", "src/代码.py"),
    ("grep", "pattern", "查询" * 140 + " sk-" + "1"*26, None),
    ("glob", "pattern", "*.py", "*.py"),
    ("settings", "query", "草稿", None),
    ("discovery", "query", {"nested": "secret"}, None),
    ("tool", "path", "正文", None),
])
def test_only_safe_target_is_retained(kind, field, value, expected):
    ui = _ui(kind, field, value)
    assert ui.activity.target == expected
    assert ui.activity.running["en"] == "Processing"
    assert retained_ui(ui) == {"activity": {"category": kind, **({"target": expected} if expected else {})}}


def test_relative_projection_and_unicode_boundaries(tmp_path):
    path = tmp_path / "src" / "a.py"
    with workspace_context("00000000-0000-4000-8000-000000000001", tmp_path):
        assert _ui("read", "path", str(path)).activity.target == "src/a.py"
        assert _ui("read", "path", str(path / "../b.py")).activity.target is None
        assert _ui("read", "path", "/etc/passwd").activity.target is None
    for cluster in ("读", "👨‍💻", "e\u0301"):
        target = _ui("grep", "pattern", cluster * 180).activity.target
        assert target.endswith("…") and len(target.encode()) <= 512
        glyphs = regex.findall(r"\X", target)
        assert len(glyphs) <= 160 and set(glyphs[:-1]) == {cluster}
    assert project_tool_ui(None, {"key": "secret"}) is None
    with pytest.raises(ValidationError):
        _ui("read", "nested.password", "secret")


def test_subcall_state_and_first_sequence_ignore_completion_order():
    calls = [{"sequence": i, "status": "success", "ui": {"activity": {"category": c}}}
             for i, c in enumerate(["read", "write", "read", "command", "edit", "settings"])]
    calls.extend({"sequence": 6 + i, "status": "error", "error": {"code": code}}
                 for i, code in enumerate(["aborted", "tool_not_found", "tool_outcome_unknown", "tool_error"]))
    calls.append({"sequence": 10, "status": "partial", "error": {"code": "write_error"}})
    summary = result_ui(None, calls[::-1]).program
    assert summary.states == {"succeeded": 6, "partial": 1, "cancelled": 1, "not_started": 1, "unknown": 1, "failed": 1}
    assert len(summary.categories) == 5
    assert next(c for c in summary.categories if c.category == "read").model_dump() == {
        "category": "read", "count": 2, "first": 0,
    }



def test_declaration_and_projection_cannot_supply_each_others_fields():
    from backyard_plugin_sdk.tool_ui import ToolCallUi, ToolUi

    with pytest.raises(ValidationError):
        ToolUi.model_validate({"activity": {"target": "forged"}})
    with pytest.raises(ValidationError):
        ToolUi.model_validate({"program": {"states": {"succeeded": 1}, "categories": []}})
    with pytest.raises(ValidationError):
        ToolCallUi.model_validate({"activity": {"target_field": "path"}})
