"""已结清 task 的闲置父历史不得进入冷启动恢复。"""

from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest

from app.core.sqlite_state import load_sql
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - pytest 显式注册共享 fixture
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
    terminate_process,
)


async def _hard_restart_with_damaged_idle_parent(case: CommunicationCase, parent_index: Path) -> tuple[int, bytes]:
    previous = case.backend
    previous_pid = previous.process.pid
    await asyncio.to_thread(terminate_process, previous.process, force=True)
    assert previous.process.returncode == (1 if os.name == "nt" else -signal.SIGKILL)
    await asyncio.to_thread(close_backend_process, previous)

    # fixture 为本测试准备独立工作区；停掉 Backend 后，将父 Rollout 标记为
    # 一个含局部 FK 损坏、无法升级的旧版本。
    with closing(sqlite3.connect(parent_index)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        # v90 的同一份冻结选段仍由每个请求独立持有。只逆转 v91 的目录共享。
        sql = load_sql("app.services.infrastructure.rollout_context.storage.migrations", "v89_sqlite_to_v90_sqlite.sql")
        ranges = sql[sql.index("CREATE VIEW context_assembly_range_members AS"):sql.index("CREATE VIEW context_assembly_selections AS")]
        connection.executescript("""
            INSERT INTO context_assembly_ranges
            SELECT root.seal_sequence, r.plan_ordinal, r.context_start, r.member_count, r.run_length, r.gap_length
            FROM context_range_roots root JOIN context_range_segments r USING(directory)
            WHERE r.plan_ordinal < root.prefix_end;
            DROP VIEW context_assembly_range_members;
            DROP VIEW context_assembly_all_ranges;
            DROP TRIGGER retire_range_root;
            DROP TABLE context_range_roots;
            DROP TABLE context_range_segments;
            UPDATE database_meta SET schema_version=90;
        """ + ranges)
        connection.execute(
            "UPDATE schema_migrations SET to_version=90,migration_name='rollout_sqlite_v90',migration_checksum=?",
            (sha256(b"rollout_sqlite_v90").hexdigest(),),
        )
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        connection.execute(
            "INSERT INTO context_assembly_contribution_uses(seal_sequence,contribution_ordinal,description_id) "
            "VALUES (9999999,0,9999999)",
        )
    with closing(sqlite3.connect(parent_index)) as check:
        assert check.execute("SELECT schema_version FROM database_meta").fetchone() == (90,)
        assert check.execute("PRAGMA foreign_key_check").fetchall()
    original_jsonl = parent_index.with_name("rollout.jsonl").read_bytes()

    case.backend = await asyncio.to_thread(
        start_backend_process,
        workspace_root=str(case.workspace),
        port=previous.port,
        log_name="settled-task-damaged-parent-restarted",
        asgi_app="tests.support.e2e_control.communication_backend_app:app",
        env_overrides={
            **case.replay.environment,
            "LITELLM_LOCAL_MODEL_COST_MAP": "true",
            "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{case.gateway.port}",
        },
    )
    assert case.backend.process.pid != previous_pid
    return previous_pid, original_jsonl


@pytest.mark.asyncio
async def test_settled_task_does_not_upgrade_idle_parent_history_on_cold_restart(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session_id = await create_session(case.client, "已结清 task 的闲置损坏父历史")
    parent_thread_id = (
        await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
    ).raise_for_status().json()["data"]["thread_id"]
    control = case.replay.control
    child_thread_id = "thr_" + control.next_uuid("thr")

    (child_call,) = await case.plan(
        session_id,
        [{"content": "已完成的子任务结果"}],
        thread_id=child_thread_id,
    )
    parent_calls = await case.plan(session_id, [
        _tool("task", {"description": "完成并回报一个独立子任务", "subagent_type": "general-purpose"}, "settled-task"),
        {"content": "父 Thread 已创建 task"},
        {"content": "父 Thread 已收到 task 结果"},
    ])
    _create_call, _parent_ack, result_call = parent_calls

    started = await case.client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({"message": {"content": "运行并结清 task"}, "run": {}}),
    )
    assert started.status_code == 200, started.text
    await _completed(case.client, started.json()["data"]["job_id"])
    async with asyncio.timeout(45):
        while not any(
            event["phase"] == "model.response_ready" and event["operation_id"] == result_call
            for event in control.events
        ):
            await asyncio.sleep(0.05)

    assert sum(
        event["phase"] == "model.request_received" and event["operation_id"] == child_call
        for event in control.events
    ) == 1
    assert sum(
        event["phase"] == "model.request_received" and event["operation_id"] == result_call
        for event in control.events
    ) == 1

    parent_index = case.main_thread_node(session_id) / "rollout/index.sqlite"
    parent_jsonl = parent_index.with_name("rollout.jsonl")
    # 上游回复就绪还不等于回报所在的 Job 已提交终态。等待父子都完成最后核销。
    with closing(sqlite3.connect(case.workspace / ".bkyd/state/workspace.sqlite")) as database, closing(
        sqlite3.connect(parent_index),
    ) as parent:
        async with asyncio.timeout(20):
            while database.execute(
                "SELECT 1 FROM thread_recovery_candidates WHERE session_id=?", (session_id,),
            ).fetchone() or parent.execute(
                "SELECT count(*) FROM executions WHERE outcome='completed'",
            ).fetchone() != (2,):
                await asyncio.sleep(.05)
    previous_model_requests = sum(event["phase"] == "model.request_received" for event in control.events)
    previous_pid, original_jsonl = await _hard_restart_with_damaged_idle_parent(case, parent_index)

    # 启动 readiness 和普通目录访问不能以打开闲置父历史作为前置条件。
    sessions = await case.client.get("/api/v1/sessions")
    assert sessions.status_code == 200, sessions.text
    session_list = await case.client.get("/api/v1/session-catalog/export")
    assert session_list.status_code == 200, session_list.text
    assert any(item["node_id"] == session_id for item in session_list.json()["data"]["items"])

    with closing(sqlite3.connect(parent_index)) as connection:
        version_after_startup = connection.execute(
            "SELECT schema_version FROM database_meta WHERE singleton_id=1",
        ).fetchone()[0]
    assert version_after_startup == 90
    assert parent_jsonl.read_bytes() == original_jsonl
    assert sum(event["phase"] == "model.request_received" for event in control.events) == previous_model_requests

    # 真实打开旧父历史才应报告局部升级故障，不能修复或覆盖原件。
    parent_history = await case.client.get(
        f"/api/v1/sessions/{session_id}/bootstrap", params={"thread_id": parent_thread_id},
    )
    assert parent_history.status_code >= 400, parent_history.text
    with closing(sqlite3.connect(parent_index)) as connection:
        version_after_open = connection.execute(
            "SELECT schema_version FROM database_meta WHERE singleton_id=1",
        ).fetchone()[0]
    assert version_after_open == 90
    assert parent_jsonl.read_bytes() == original_jsonl

    case.record("settled-task-idle-parent-cold-restart", {
        "old_backend_pid": previous_pid,
        "new_backend_pid": case.backend.process.pid,
        "session_id": session_id,
        "parent_thread_id": parent_thread_id,
        "child_thread_id": child_thread_id,
        "task_child_model_requests": 1,
        "parent_result_model_requests": 1,
        "model_request_count_before_restart": previous_model_requests,
        "model_request_count_after_restart": sum(
            event["phase"] == "model.request_received" for event in control.events
        ),
        "workspace_http_requests_after_restart": 3,
        "parent_rollout_version_after_startup": version_after_startup,
        "parent_rollout_version_after_explicit_history_open": version_after_open,
        "parent_jsonl_preserved": True,
        "explicit_parent_history_status": parent_history.status_code,
    })
