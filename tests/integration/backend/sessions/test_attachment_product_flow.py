"""真实 Gateway、PTY 和产品 fork 串联附件处理与冷恢复。"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.filesystem import native_io_path
from app.core.resource_uri import file_uri_child, parse_resource_uri
from app.services.infrastructure.attachment_blob_catalog.store import (
    AttachmentBlobStore,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.rollout_context.test_execution_history_storage import (
    _fork,
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.attachment_uploads import upload
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.fork_deadline import ForkDeadlineRegistry
from tests.support.sealed_request_audit import (
    assert_captured_inputs,
    expected_replay_profile,
    sealed_request_inputs,
)


def _sqlite_sidecar_boundary_workspace(context: TestRunContext, model_port: int, gateway_port: int) -> Path:
    if os.name == "nt":
        # 主库仍在 MAX_PATH 内，WAL/SHM 跨界；完整产品流不能靠缩短根目录绕过。
        index = context.workspace_root / ".bkyd/sessions/1970/01/01" / ("s" * 36) / "threads" / ("t" * 36) / "rollout/index.sqlite"
        padding = 258 - len(str(index))
        assert padding > 1, str(index)
        context = replace(context, workspace_root=context.workspace_root / ("x" * (padding - 1)))
    return prepare_communication_workspace(context, model_port, gateway_port)


@pytest.mark.parametrize("communication_case", [{"resources": True, "prepare_workspace": _sqlite_sidecar_boundary_workspace}], indirect=True)
async def test_upload_shell_read_fork_and_restart_share_original_directory(
    communication_case: CommunicationCase,
    fork_deadlines: ForkDeadlineRegistry,
) -> None:
    case = communication_case
    regular_file = case.workspace / "ordinary-input.txt"
    regular_file.write_text("ordinary-file-for-product-flow", encoding="utf-8")
    session = await create_session(case.client, "附件完整处理来源")
    await case.plan(session, [{"content": "附件已接受"}])
    response = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "保留原件并处理附件", "attachments": [
            {"file_id": regular_file.name},
            upload(b"original-for-product-flow").model_dump(mode="json"),
        ]}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    await _completed(case.client, response.json()["data"]["job_id"])
    history = await case.client.post(f"/api/v1/sessions/{session}/history", json={"direction": "head", "turns": 10})
    assert history.status_code == 200, history.text
    ordinary, original = history.json()["data"]["items"][0]["user_messages"][0]["attachments"]
    assert parse_resource_uri(ordinary["file_id"]).kind == "files"
    assert ordinary.get("directory_uri") is None and ordinary.get("availability") is None
    derived = file_uri_child(original["directory_uri"], "derived", "result.txt")
    program = (
        "from pathlib import Path; "
        "text=Path('../original/content').read_text(encoding='utf-8'); "
        "Path('result.txt').write_text(text+' processed',encoding='utf-8'); "
        "print('attachment-processing-complete')"
    )
    arguments = [sys.executable, "-c", program]
    calls = await case.plan(session, [
        _tool("exec_command", {
            "cmd": subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments),
            "workdir": file_uri_child(original["directory_uri"], "derived"), "yield_time_ms": 1000,
        }, "process-original"),
        _tool("read_file", {"path": derived}, "read-derived"),
        {"content": "派生文件已读取"},
    ])
    response = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "在目录中处理原件并读取结果", "attachments": [
            {"file_id": ordinary["file_id"]}, {"file_id": original["file_id"]},
        ]},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    await _completed(case.client, response.json()["data"]["job_id"])
    shell = case.tool_result(session, calls[0] + ":tool-call:process-original")
    assert shell["tool_outcome"] == "success" and shell["execution_confirmed"] is True, shell
    assert isinstance(shell["content"], str)
    assert json.loads(shell["content"])["exit_code"] == 0
    assert "attachment-processing-complete" in shell["content"]
    read = case.tool_result(session, calls[1] + ":tool-call:read-derived")
    assert read["tool_outcome"] == "success" and read["execution_confirmed"] is True, read
    assert isinstance(read["content"], str)
    assert "original-for-product-flow processed" in read["content"], read
    saved = await case.client.get("/api/v1/workspace/files/content", params={"path": derived})
    assert saved.status_code == 200 and saved.json()["data"]["content"] == "original-for-product-flow processed", saved.text
    index = case.main_thread_node(session) / "rollout/index.sqlite"
    if os.name == "nt":
        assert len(str(index)) == 258
        assert native_io_path(index).is_file()
    source_canonical = native_io_path(case.main_thread_node(session) / "rollout/rollout.jsonl").read_bytes()
    point = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={"mode": "full_rollout_copy"})
    assert point.status_code == 200, point.text
    fork = await _fork(case.client, session, point.json()["data"], fork_deadlines, mode="full_rollout_copy", key="attachment-product-flow")
    assert isinstance(fork["session"], dict)
    target = fork["session"]["session_id"]
    assert isinstance(target, str)
    assert target != session
    resources = fork["resources"]
    assert isinstance(resources, list)
    assert [resource["resource_uri"] for resource in resources] == [original["file_id"]]
    assert isinstance(fork["source_uri"], str)
    assert parse_resource_uri(fork["source_uri"]).gateway_authority == case.gateway_id
    assert parse_resource_uri(fork["source_uri"], local_gateway_id=case.gateway_id) == parse_resource_uri(
        point.json()["data"]["source_uri"], local_gateway_id=case.gateway_id,
    )
    assert native_io_path(case.main_thread_node(target) / "rollout/rollout.jsonl").read_bytes() == source_canonical
    await case.hard_restart()
    history = await case.client.post(f"/api/v1/sessions/{target}/history", json={"direction": "head", "turns": 10})
    assert history.status_code == 200, history.text
    cold_ordinary, restored = history.json()["data"]["items"][0]["user_messages"][0]["attachments"]
    assert cold_ordinary == ordinary
    assert restored["file_id"] == original["file_id"]
    assert restored["directory_uri"] == original["directory_uri"]
    assert restored["availability"] == "available"
    target_calls = await case.plan(target, [
        _tool("read_file", {"path": original["file_id"]}, "cold-original"),
        _tool("read_file", {"path": derived}, "cold-derived"),
        _tool("read_file", {"path": ordinary["file_id"]}, "cold-ordinary"),
        {"content": "重启后原件与处理结果均可用"},
    ])
    response = await case.client.post(f"/api/v1/sessions/{target}/messages", json=with_message_run_operation_id({
        "message": {"content": "从 fork 冷恢复读取同一原件和派生结果"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    await _completed(case.client, response.json()["data"]["job_id"])
    # 冷读使用真实新执行取得 capability，不能由测试替目标补建执行或关联。
    for call, name, expected in zip(target_calls[:3], ("cold-original", "cold-derived", "cold-ordinary"),
                                    ("original-for-product-flow", "original-for-product-flow processed", "ordinary-file-for-product-flow"), strict=True):
        result = case.tool_result(target, call + ":tool-call:" + name)
        assert result["tool_outcome"] == "success" and result["execution_confirmed"] is True, result
        assert isinstance(result["content"], str)
        assert expected in result["content"], result
    assert native_io_path(case.main_thread_node(session) / "rollout/rollout.jsonl").read_bytes() == source_canonical
    assert native_io_path(case.main_thread_node(target) / "rollout/rollout.jsonl").read_bytes().startswith(source_canonical)
    verified = set()
    profile = expected_replay_profile(case.workspace, gateway_id=case.gateway_id, workspace_id=case.backend.workspace_id)
    with (
        closing(AttachmentBlobStore(case.workspace)) as store,
        RolloutCheckpointSaver(case.workspace / ".bkyd/sessions", attachment_store=store) as saver,
    ):
        for owner_session in (session, target):
            index = case.main_thread_node(owner_session) / "rollout/index.sqlite"
            with closing(sqlite3.connect(native_io_path(index))) as connection:
                owner = current_scope(connection)
                assemblies = connection.execute("SELECT model_call_id,assembly_id FROM context_assemblies").fetchall()
            assert owner[0] == owner_session
            for call_id, assembly_id in assemblies:
                # 副本通过自己的目录读选集，继承的模型调用仍保留来源身份。
                snapshot = saver.get_context_assembly(*owner, assembly_id=assembly_id)
                identity = case.planned_calls[call_id]
                assert (snapshot.session_id, snapshot.thread_id, snapshot.model_call_id) == (
                    identity["session_id"], identity["thread_id"], call_id,
                )
                assert snapshot.request_hash is None and not snapshot.has_wire_request
                assert snapshot.provider_version == profile.identity()
                assert_captured_inputs(snapshot, sealed_request_inputs(saver, *owner, snapshot), case.request(call_id))
                verified.add(call_id)
    assert verified == set(case.planned_calls)
    case.record("attachment-product-flow", {
        "source_session": session, "fork": fork, "attachment": original, "sqlite_path_characters": len(str(index)),
        "source_calls": calls, "target_calls": target_calls,
        "shell_result": shell, "read_result": read,
    })
