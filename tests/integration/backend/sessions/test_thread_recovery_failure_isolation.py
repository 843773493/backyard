"""真实 Backend 重启时，单个 Thread 的坏恢复数据不影响其它 Thread 和工作区。"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from app.core.identifier import create_prefixed_id
from app.core.path_utils import get_session_path_resolver
from app.core.workspace_identity import read_workspace_id
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import CommunicationCase, _completed, _tool
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - 显式注册共享 fixture
)
from tests.support.workspaces import install_test_workspace_config


@pytest.mark.asyncio
async def test_bad_thread_recovery_data_does_not_block_sibling_or_second_workspace(
    communication_case: CommunicationCase, tmp_path: Path,
) -> None:
    case = communication_case
    source_session = await create_session(case.client, "恢复隔离父会话")
    parent_thread_id = (await case.client.get(
        f"/api/v1/sessions/{source_session}/main-thread",
    )).raise_for_status().json()["data"]["thread_id"]

    child_thread_id = "thr_" + case.replay.control.next_uuid("thr")
    (child_call,) = await case.plan(
        source_session, [{"content": "子 Thread 已完成，不应因恢复重跑"}], thread_id=child_thread_id,
    )
    parent_calls = await case.plan(source_session, [
        _tool("task", {"description": "完成一个只用于恢复隔离测试的子任务", "subagent_type": "general-purpose"}, "isolation-task"),
        {"content": "父任务已创建"},
        {"content": "父任务已收取结果"},
    ])
    _create_call, _parent_ack, parent_result = parent_calls
    started = await case.client.post(
        f"/api/v1/sessions/{source_session}/messages",
        json=with_message_run_operation_id({"message": {"content": "创建并完成测试 child"}, "run": {}}),
    )
    assert started.status_code == 200, started.text
    await _completed(case.client, started.json()["data"]["job_id"])
    async with asyncio.timeout(45):
        while not any(
            event["phase"] == "model.response_ready" and event["operation_id"] == parent_result
            for event in case.replay.control.events
        ):
            await asyncio.sleep(0.05)

    resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
    child_node = resolver.resolve_thread_node(source_session, child_thread_id)
    child_index = child_node / "rollout/index.sqlite"
    assert child_index.is_file()
    # 只破坏 child 的私有 rollout；同一 session 的 parent 仍可单独读写。
    child_index.write_bytes(b"not a sqlite database")

    missing_thread_id = create_prefixed_id("thr")
    # 通过原状态库的 SQLite 文件注入陈旧候选，避免创建第二个 ownership owner。
    with closing(sqlite3.connect(case.workspace / ".bkyd/state/workspace.sqlite")) as connection:
        connection.executemany(
            "INSERT INTO thread_recovery_candidates(session_id, thread_id) VALUES (?, ?)",
            [(source_session, missing_thread_id), (source_session, child_thread_id)],
        )
        connection.commit()

    sibling_root = tmp_path / "second-workspace"
    sibling_root.mkdir()
    install_test_workspace_config(
        workspace_root=sibling_root,
        config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    created = await case.client.post(
        "/api/gateway/managed-workspaces", json={"root_path": str(sibling_root)},
    )
    assert created.status_code == 200, created.text
    sibling_workspace_id = read_workspace_id(sibling_root)
    sibling = httpx.AsyncClient(
        base_url=case.client.base_url,
        headers={**case.client.headers, "X-Backyard-Workspace-Id": sibling_workspace_id},
        timeout=90,
    )
    try:
        sibling_health = await sibling.get("/api/v1/sessions")
        assert sibling_health.status_code == 200, sibling_health.text
        sibling_session = await create_session(sibling, "第二工作区恢复隔离")
        sibling_thread_id = (await sibling.get(
            f"/api/v1/sessions/{sibling_session}/main-thread",
        )).raise_for_status().json()["data"]["thread_id"]

        previous_pid = case.backend.process.pid
        await case.hard_restart()
        assert case.backend.process.pid != previous_pid

        # 单个 child 恢复失败后，同一会话的父 Thread 仍应能继续对话。
        (parent_health_call,) = await case.plan(source_session, [{"content": "同会话健康 Thread 仍可继续"}], thread_id=parent_thread_id)
        parent_reply = await case.client.post(
            f"/api/v1/sessions/{source_session}/messages",
            json=with_message_run_operation_id({"message": {"content": "检查同会话恢复隔离"}, "run": {}}),
        )
        assert parent_reply.status_code == 200, parent_reply.text
        await _completed(case.client, parent_reply.json()["data"]["job_id"])
        assert sum(
            event["phase"] == "model.request_received" and event["operation_id"] == parent_health_call
            for event in case.replay.control.events
        ) == 1

        sibling_reopened = await sibling.get(f"/api/v1/sessions/{sibling_session}/main-thread")
        assert sibling_reopened.status_code == 200, sibling_reopened.text
        assert sibling_reopened.json()["data"]["thread_id"] == sibling_thread_id
        assert sum(
            event["phase"] == "model.request_received" and event["operation_id"] == child_call
            for event in case.replay.control.events
        ) == 1
        recovery_log = (case.workspace / ".bkyd/logs/communication-restarted.stderr.log").read_text(
            encoding="utf-8",
        )
        assert f"thread_id={child_thread_id} stage=prepare" in recovery_log
        assert f"thread_id={missing_thread_id} stage=prepare" in recovery_log

        with closing(sqlite3.connect(case.workspace / ".bkyd/state/workspace.sqlite")) as connection:
            rows = connection.execute(
                "SELECT session_id, thread_id FROM thread_recovery_candidates WHERE session_id=? ORDER BY thread_id",
                (source_session,),
            ).fetchall()
        assert rows == [(source_session, child_thread_id), (source_session, missing_thread_id)]
        case.record("thread-recovery-failure-isolation", {
            "old_backend_pid": previous_pid,
            "new_backend_pid": case.backend.process.pid,
            "source_session": source_session,
            "healthy_parent_thread": parent_thread_id,
            "bad_child_thread": child_thread_id,
            "missing_candidate_thread": missing_thread_id,
            "second_workspace_id": sibling_workspace_id,
            "second_workspace_session": sibling_session,
            "healthy_parent_model_call": parent_health_call,
            "child_model_call_count": sum(
                event["phase"] == "model.request_received" and event["operation_id"] == child_call
                for event in case.replay.control.events
            ),
            "candidate_rows_preserved": rows,
            "recovery_log_has_two_local_failures": True,
        })
    finally:
        await sibling.aclose()
