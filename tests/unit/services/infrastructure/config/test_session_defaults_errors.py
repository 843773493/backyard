"""会话默认设置的原生 I/O 与损坏值留在原因链，公开错误只定位逻辑字段。"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.infrastructure.config.session_defaults import SessionDefaults


@pytest.fixture
def defaults_case(tmp_path: Path):
    def validate_agent(value):
        if value not in {"default", "reviewer"}:
            raise ValueError(f"unknown agent: {value}")
        return value

    def resolve_model(agent, value=None):
        validate_agent(agent)
        if value is None:
            return "primary"
        if value not in {"primary", "backup"}:
            raise ValueError(f"unknown model: {value}")
        return value

    service = SessionDefaults(
        workspace_root=tmp_path, validate_agent_id=validate_agent,
        resolve_agent_model_plan_id=resolve_model, default_agent_id_provider=lambda: "default",
    )
    service.set_workspace_default_agent("reviewer")
    service.set_workspace_default_model_plan("reviewer", "backup")
    path = service.workspace_session_defaults_path()
    return SimpleNamespace(service=service, path=path, root=tmp_path, original=path.read_bytes())


@pytest.mark.parametrize("stage", ["stat", "read", "mkdir", "write", "replace"])
@pytest.mark.parametrize("error_number", [errno.EACCES, errno.EIO])
def test_session_defaults_io_errors_preserve_type_errno_cause_and_original(
    defaults_case, monkeypatch: pytest.MonkeyPatch, stage: str, error_number: int,
):
    case = defaults_case
    method = {"stat": "exists", "read": "read_text", "mkdir": "mkdir", "write": "write_text", "replace": "replace"}[stage]
    target = case.path.parent if stage == "mkdir" else case.path
    actual = getattr(Path, method)
    fault = OSError(error_number, f"private-input.txt {case.root}", str(target), None, str(target))

    def fail(path, *args, **kwargs):
        destination = args[0] if stage == "replace" else path
        if destination == target:
            raise fault
        return actual(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if stage == "write":
            open_stream = os.fdopen

            def failing_stream(*args, **kwargs):
                stream = open_stream(*args, **kwargs)
                handle = MagicMock(wraps=stream)
                handle.__exit__.side_effect = stream.__exit__
                handle.write.side_effect = fault
                return handle

            patch.setattr(os, "fdopen", failing_stream)
        else:
            patch.setattr(Path, method, fail)
        with pytest.raises(type(fault)) as caught:
            if stage in {"stat", "read"}:
                case.service.get_workspace_default_agent_id()
            else:
                case.service.set_workspace_default_agent("default")
    assert caught.value.__cause__ is fault and caught.value.errno == error_number
    assert caught.value.filename is None and caught.value.filename2 is None
    message = str(caught.value)
    assert "artifact=session_defaults" in message
    assert f"stage={'read' if stage in {'stat', 'read'} else 'write'}" in message
    assert str(case.root) not in message and "private-input.txt" not in message
    assert case.path.read_bytes() == case.original
    assert not list(case.path.parent.glob(f".{case.path.name}.*"))
    assert case.service.get_workspace_default_agent_id() == "reviewer"
    case.service.set_workspace_default_agent("default")
    assert case.service.get_workspace_default_agent_id() == "default"
    assert not list(case.path.parent.glob(f".{case.path.name}.*"))


@pytest.mark.parametrize("failure", [
    "shape", "version", "json", "utf8", "agent_type", "agent_unknown",
    "model_map", "model_type", "model_unknown",
])
def test_session_defaults_invalid_data_is_not_echoed_or_rewritten(defaults_case, failure):
    case = defaults_case
    private_input = str(case.root / "private-input.txt")
    payload = json.loads(case.original)
    if failure == "shape":
        payload = []
    elif failure == "version":
        payload["schema_version"] = private_input
    elif failure.startswith("agent"):
        payload["default_agent_id"] = {private_input: True} if failure == "agent_type" else private_input
    elif failure == "model_map":
        payload["model_plan_by_agent"] = private_input
    elif failure == "model_type":
        payload["model_plan_by_agent"]["reviewer"] = {private_input: True}
    elif failure == "model_unknown":
        payload["model_plan_by_agent"]["reviewer"] = "unknown-model"
    corrupted = json.dumps(payload).encode()
    if failure == "json":
        corrupted = ('{\n "' + private_input + '":').encode()
    elif failure == "utf8":
        corrupted = b"\xff" + private_input.encode()
    case.path.write_bytes(corrupted)
    expected = {
        "shape": TypeError, "version": ValueError, "json": json.JSONDecodeError,
        "utf8": UnicodeDecodeError, "agent_type": TypeError, "agent_unknown": ValueError,
        "model_map": TypeError, "model_type": ValueError, "model_unknown": ValueError,
    }[failure]
    with pytest.raises(expected) as caught:
        if failure.startswith("model"):
            case.service.get_workspace_default_model_plan_id("reviewer")
        else:
            case.service.get_workspace_default_agent_id()
    message = str(caught.value)
    assert type(caught.value) is expected
    assert "artifact=session_defaults" in message
    assert str(case.root) not in message and "private-input.txt" not in message
    if failure == "json":
        assert isinstance(caught.value, json.JSONDecodeError)
        assert isinstance(caught.value.__cause__, json.JSONDecodeError)
        assert (caught.value.lineno, caught.value.colno, caught.value.pos) == (
            caught.value.__cause__.lineno, caught.value.__cause__.colno, caught.value.__cause__.pos,
        )
    elif failure == "utf8":
        assert isinstance(caught.value, UnicodeDecodeError)
        assert isinstance(caught.value.__cause__, UnicodeDecodeError)
        assert (caught.value.start, caught.value.end) == (0, 1)
    elif failure.endswith("unknown"):
        field = "default_agent_id" if failure == "agent_unknown" else "model_plan_by_agent"
        assert f"field={field}" in message
        assert type(caught.value.__cause__) is ValueError
        assert (private_input if failure == "agent_unknown" else "unknown-model") in str(caught.value.__cause__)
    else:
        rule = {
            "shape": "必须是对象", "version": "版本非法", "agent_type": "Agent 必须是非空字符串",
            "model_map": "方案映射必须是对象", "model_type": "方案 ID 无效",
        }[failure]
        assert rule in message
    assert case.path.read_bytes() == corrupted
    assert not case.path.with_suffix(".json.tmp").exists()
    case.path.write_bytes(case.original)
    assert case.service.get_workspace_default_agent_id() == "reviewer"
    assert case.service.get_workspace_default_model_plan_id("reviewer") == "backup"


def test_session_defaults_missing_file_uses_static_defaults_without_creating_file(defaults_case):
    case = defaults_case
    case.path.unlink()
    assert case.service.get_workspace_default_agent_id() == "default"
    assert case.service.get_workspace_default_model_plan_id("reviewer") == "primary"
    assert not case.path.exists()
