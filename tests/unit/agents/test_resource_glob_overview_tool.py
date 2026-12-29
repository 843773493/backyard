"""真实 glob 概览入口的共享导航、路径语义和有界结果。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.tools import StructuredTool

from app.agents.workspace_backend import build_workspace_backend
from app.core.resource_uri import resource_display_uri
from app.core.workspace_identity import load_or_create_workspace_id
from app.services.infrastructure.resource_platform.sources import resource_navigation


@pytest.fixture
def overview_case(configure_filesystem_tools, tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    middleware = FilesystemMiddleware(backend=build_workspace_backend(workspace), tool_token_limit_before_evict=None)
    old_ls = next(tool for tool in middleware.tools if tool.name == "ls")

    def forbidden_backend(*args, **kwargs):
        pytest.fail("ls 不应再调用 DeepAgents backend")

    async def forbidden_async_backend(*args, **kwargs):
        pytest.fail("ls 不应再调用 DeepAgents backend")

    old_ls.func, old_ls.coroutine = forbidden_backend, forbidden_async_backend
    owner = configure_filesystem_tools(middleware, workspace_root=workspace)
    tool = next(tool for tool in middleware.tools if tool.name == "glob")
    return workspace, owner, tool


async def _list(tool: StructuredTool, path: str, *, synchronous: bool, **limits):
    call = {"name": "glob", "args": {
        "path": path, "runtime": SimpleNamespace(tool_call_id="call_resource_overview"), **limits,
    }, "id": "call_resource_overview", "type": "tool_call"}
    # 同步入口也在已有事件循环中调用，防止实现重新套 asyncio.run。
    message = tool.invoke(call) if synchronous else await tool.ainvoke(call)
    assert message.tool_call_id == "call_resource_overview"
    return message, json.loads(message.content) if message.content.startswith("{") else message.content


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_glob_overview_native_and_uri_targets_share_owner_without_relay_cwd(overview_case, monkeypatch, tmp_path, synchronous):
    workspace, owner, tool = overview_case
    target = workspace / "src"
    target.mkdir()
    (target / "中文 %.txt").write_text("actual", encoding="utf-8")
    relay = tmp_path / "relay"
    (relay / "src").mkdir(parents=True)
    (relay / "src" / "decoy.txt").write_text("relay decoy")
    monkeypatch.chdir(relay)
    uri = owner.input_uri("src")
    results = []
    for value in ("src", str(target), uri):
        message, result = await _list(tool, value, synchronous=synchronous)
        assert message.status == "success"
        assert str(workspace) not in message.content and str(relay) not in message.content
        assert result["node"]["uri"] == uri and result["view"] == "live"
        results.append(result)
    assert results[0] == results[1] == results[2]
    assert results[0]["entries"][0]["uri"] == uri + "/%E4%B8%AD%E6%96%87%20%25.txt"


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_glob_overview_skill_directories_reopen_encoded_children_without_tracking(overview_case, synchronous):
    workspace, _owner, tool = overview_case
    root = workspace / ".bkyd" / "skills" / "demo"
    (root / "references" / "scripts").mkdir(parents=True)
    (root / "SKILL.md").write_text("skill")
    names = ("中文 %.txt", "%2e%2e.txt", ".hidden.txt")
    for name in names:
        (root / "references" / "scripts" / name).write_text(name, encoding="utf-8")
    before = sorted(path.relative_to(workspace).as_posix() for path in workspace.rglob("*"))
    uri = resource_display_uri(scope="workspace", scope_id=load_or_create_workspace_id(workspace),
                               kind="skills", tail_segments=("demo",))
    for directory in ("references", "scripts"):
        message, result = await _list(tool, uri, synchronous=synchronous)
        assert message.status == "success"
        uri = next(entry["uri"] for entry in result["entries"] if entry["uri"].endswith("/" + directory))
    message, result = await _list(tool, uri, synchronous=synchronous)
    assert message.status == "success"
    assert {entry["uri"].rsplit("/", 1)[1] for entry in result["entries"]} == {
        "%E4%B8%AD%E6%96%87%20%25.txt", "%252e%252e.txt", ".hidden.txt",
    }
    assert all(entry["resource_shape"] == "file" and "read" in entry["operations"] for entry in result["entries"])
    assert sorted(path.relative_to(workspace).as_posix() for path in workspace.rglob("*")) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_glob_overview_pages_and_cursor_bindings_are_enforced_at_tool_entry(overview_case, synchronous):
    workspace, owner, tool = overview_case
    for name in ("a.txt", "b.txt", "c.txt"):
        (workspace / name).write_text(name)
    (workspace / "sub").mkdir()
    message, page = await _list(tool, ".", synchronous=synchronous, limit=1)
    assert message.status == "success" and page["truncated"]
    assert page["truncation_reason"] == "entry_limit" and page["next_cursor"]
    for target, limit in (("sub", 1),):
        message, error = await _list(tool, target, synchronous=synchronous, limit=limit, cursor=page["next_cursor"])
        assert message.status == "error"
        assert error["owner"] == "resource_file_operations" and error["reason"] == "invalid_cursor"
    seen = list(page["entries"])
    while page["next_cursor"]:
        message, page = await _list(tool, owner.input_uri("."), synchronous=synchronous, limit=1, cursor=page["next_cursor"])
        assert message.status == "success"
        seen.extend(page["entries"])
    assert sorted(entry["uri"].rsplit("/", 1)[-1] for entry in seen) == [".bkyd", "a.txt", "b.txt", "c.txt", "sub"]


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_glob_overview_limits_and_external_paths_fail_without_redirecting(overview_case, tmp_path, synchronous):
    workspace, _owner, tool = overview_case
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside")
    (workspace / "a.txt").write_text("a")
    (workspace / "b.txt").write_text("b")
    message, error = await _list(tool, str(outside), synchronous=synchronous)
    assert message.status == "error" and "尚未装配原生 Gateway 目录根绑定" in error
    assert "secret.txt" not in message.content
    (workspace / "escape").symlink_to(outside, target_is_directory=True)
    message, error = await _list(tool, "escape", synchronous=synchronous)
    assert message.status == "error" and error["code"] == "capability_denied"
    message, error = await _list(tool, "backyard-session://private", synchronous=synchronous)
    assert message.status == "error" and error["owner"] == "resource_uri_grammar"


def test_glob_overview_schema_exposes_navigation_limits_and_injects_runtime(overview_case):
    _workspace, _owner, tool = overview_case
    schema = tool.tool_call_schema.model_json_schema()
    assert set(schema["properties"]) == {"path", "pattern", "ignore_mode", "limit", "cursor"}
    assert not schema.get("required")
    assert tool._injected_args_keys == {"runtime"}


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
async def test_glob_overview_response_budget_is_enforced_before_tool_delivery(overview_case, synchronous):
    workspace, _owner, tool = overview_case
    for index in range(200):
        (workspace / (f"{index:02}-" + "x" * 90 + ".txt")).write_text("bounded")
    message, result = await _list(tool, ".", synchronous=synchronous)
    assert message.status == "success" and len(message.model_dump_json().encode()) <= 32768
    assert result["truncated"] and result["truncation_reason"] == "response_byte_limit"
    assert result["entries"] and result["next_cursor"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", [False, True])
@pytest.mark.parametrize("synchronous", [False, True])
async def test_glob_overview_io_errors_keep_domain_and_original_diagnostics(overview_case, monkeypatch, caplog, transport, synchronous):
    workspace, owner, tool = overview_case
    error = httpx.ConnectError("private endpoint http://secret-owner/") if transport else PermissionError(
        13, f"Permission denied: {workspace}", str(workspace), None, str(workspace / "private-second"),
    )

    def fail(*args, **kwargs):
        raise error

    if transport:
        async def fail_async(*args, **kwargs):
            raise error
        monkeypatch.setattr(owner, "navigate_sync", fail)
        monkeypatch.setattr(owner, "navigate", fail_async)
    else:
        monkeypatch.setattr(resource_navigation.os, "scandir", fail)
    try:
        message, result = await _list(tool, ".", synchronous=synchronous)
    finally:
        monkeypatch.undo()
    assert message.status == "error"
    assert (result["owner"], result["code"], result["reason"]) == (
        "resource_file_operations", "execution_failed", "transport" if transport else "filesystem",
    )
    assert "secret-owner" not in message.content
    assert type(error).__name__ in caplog.text and str(error) in caplog.text
    if not transport:
        assert result["type"] == "PermissionError" and result["errno"] == 13
        assert str(workspace) in caplog.text
