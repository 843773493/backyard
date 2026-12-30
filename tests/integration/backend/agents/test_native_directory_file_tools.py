"""真实模型工具装配访问未注册目录；Provider 复用共享精确回放。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from app.core.resource_uri import parse_resource_uri
from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - fixture 沿当前文件隔离
)


@pytest.fixture(autouse=True)
def local_model_metadata(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")


async def test_model_tools_reopen_native_directory_without_registration(communication_case: CommunicationCase):
    case = communication_case
    external = case.artifacts / "模型 未注册%"
    external.mkdir()
    file = external / "中文 文件%.txt"
    file.write_text("native-directory-needle Ω\n", encoding="utf-8")
    created = external / "created.txt"
    decoy = case.workspace.joinpath(*file.parts[1:])
    decoy.parent.mkdir(parents=True)
    decoy.write_text("WORKSPACE REDIRECT DECOY\n")
    database = case.workspace.parent / "backyard-home/state/gateway/gateway.sqlite"

    def registry():
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            return connection.execute("SELECT * FROM gateway_workspace_registry ORDER BY workspace_id").fetchall()

    before = registry()
    session = await create_session(case.client, "模型读取未注册目录")
    first_call, = await case.plan(session, [_tool("glob", {"path": str(external)}, "call_native_overview")])
    listing_call = first_call + ":tool-call:call_native_overview"
    case.replay.control.arm(listing_call, "test.tool_result.accepted")
    accepted = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "native-directory-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    try:
        await asyncio.to_thread(case.replay.control.acknowledged, listing_call, "test.tool_result.accepted", 30)
        observed = case.tool_result(session, listing_call)
        listing = json.loads(observed["content"])["result"]
        entry, = listing["entries"]
        root = parse_resource_uri(listing["node"]["uri"])
        assert root.scope == "gateway" and root.scope_id == case.gateway_id and root.kind == "files"
        assert entry["uri"].startswith(root.display_uri + "/")
        calls = await case.plan(session, [
            _tool("glob", {"path": root.display_uri, "pattern": "*.txt"}, "call_native_glob"),
            _tool("read_file", {"path": str(file)}, "call_native_absolute_read"),
            _tool("read_file", {"path": entry["uri"]}, "call_native_uri_read"),
            _tool("grep", {"path": root.display_uri, "pattern": "native-directory-needle", "output_mode": "content"}, "call_native_grep"),
            _tool("edit_file", {"file_path": str(file), "old_string": "needle", "new_string": "changed"}, "call_native_edit"),
            _tool("write_file", {"file_path": str(created), "content": "created"}, "call_native_write"),
            _tool("apply_patch", {"target": str(external), "explanation": "在同一目录继续编辑",
                "input": f"*** Begin Patch\n*** Update File: {file.name}\n@@\n-native-directory-changed Ω\n+patched Ω\n*** End Patch"}, "call_native_patch"),
            {"content": "未注册目录文件工具验证完成"},
        ])
    finally:
        case.replay.control.release(listing_call, "test.tool_result.accepted")
    opened = await wait_for_opened_message(case.client, accepted.json()["data"])
    await _completed(case.client, opened["job_id"])
    tool_results = [message for message in case.request(calls[-1])["messages"] if message["role"] == "tool"]
    assert json.loads(tool_results[0]["content"])["result"] == listing
    assert json.loads(tool_results[1]["content"])["result"]["entries"] == [entry]
    assert tool_results[2]["content"] == tool_results[3]["content"]
    assert "1\tnative-directory-needle Ω" in json.loads(tool_results[3]["content"])["result"]
    assert "sha256:" not in json.loads(tool_results[3]["content"])["result"]
    assert entry["uri"] in tool_results[4]["content"] and "native-directory-needle Ω" in tool_results[4]["content"]
    paths = (entry["uri"], root.display_uri + "/created.txt", entry["uri"])
    for message, expected in zip(tool_results[5:], paths, strict=True):
        result = json.loads(message["content"])["result"]
        assert (result["status"], result["effect"]) == ("success", "completed"), result
        published, = result["files"]
        assert published["path"] == expected and published["state"] == "published"
    wire = json.dumps(tool_results, ensure_ascii=False)
    assert str(external) not in wire and "WORKSPACE REDIRECT DECOY" not in wire
    assert len(tool_results) == 8
    assert file.read_text() == "patched Ω\n" and decoy.read_text() == "WORKSPACE REDIRECT DECOY\n"
    assert created.read_text() == "created" and not (decoy.parent / created.name).exists()
    assert registry() == before
    assert not (external / ".bkyd").exists()
    case.record("native-directory-tools", {"results": tool_results, "registry_before": before, "registry_after": registry()})


@pytest.mark.parametrize("communication_case", [{"resources": True}], indirect=True)
async def test_agent_edits_workspace_settings_with_regular_tools(communication_case: CommunicationCase):
    import os

    import commentjson

    case = communication_case
    path = ".bkyd/workspace.jsonc"
    source = case.workspace / path
    original = source.read_text(encoding="utf-8")
    line, = (line for line in original.splitlines() if '"config_version"' in line)
    session = await create_session(case.client, "直接编辑工作区配置")
    shell = "echo // from-shell" + (" >> .bkyd\\workspace.jsonc" if os.name == "nt" else " >> " + path)
    calls = await case.plan(session, [
        _tool("edit_file", {"file_path": path, "old_string": line, "new_string": line + " // from-edit"}, "direct-edit"),
        _tool("apply_patch", {"target": ".", "explanation": "只修改配置注释",
              "input": f"*** Begin Patch\n*** Update File: {path}\n@@\n-{line} // from-edit\n+{line} // from-patch\n*** End Patch"}, "direct-patch"),
        _tool("exec_command", {"cmd": shell, "workdir": "."}, "direct-shell"),
        {"content": "已核对直接编辑结果"},
    ])
    accepted = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "修改当前工作区配置注释"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    opened = await wait_for_opened_message(case.client, accepted.raise_for_status().json()["data"])
    await _completed(case.client, opened["job_id"])
    messages = [item for item in case.request(calls[-1])["messages"] if item["role"] == "tool"]
    assert [item["tool_call_id"] for item in messages] == ["direct-edit", "direct-patch", "direct-shell"]
    for item in messages:
        data = json.loads(item["content"])
        assert data["status"] == "success", data.get("error")
    saved = source.read_text(encoding="utf-8")
    assert "// from-patch" in saved and "// from-shell" in saved and "// from-edit" not in saved
    assert commentjson.loads(saved) == commentjson.loads(original)
