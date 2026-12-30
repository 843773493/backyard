"""真实 Backend 强退后只恢复已持久的子执行结果回传。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.domain.itemized.runtime_wakeup import runtime_source_operation_digest
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    CommunicationCase,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - 显式注册共享 fixture
)
from tests.support.e2e_control.harness import control_request


async def _wait_model_ready(case: CommunicationCase, call_id: str) -> None:
    async with asyncio.timeout(45):
        while not any(
            event["phase"] == "model.response_ready" and event["operation_id"] == call_id
            for event in case.replay.control.events
        ):
            await asyncio.sleep(0.05)


async def _wait_recovery_retired(database: Path, session_id: str, thread_id: str) -> None:
    async with asyncio.timeout(10):
        while True:
            with closing(sqlite3.connect(database)) as connection:
                pending = connection.execute(
                    "SELECT 1 FROM thread_recovery_candidates WHERE session_id=? AND thread_id=?",
                    (session_id, thread_id),
                ).fetchone()
            if pending is None:
                return
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_terminal_child_result_is_delivered_once_after_backend_hard_restart(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session_id = await create_session(case.client, "强退后找回子 Thread 结果")
    parent_thread_id = (
        await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
    ).raise_for_status().json()["data"]["thread_id"]
    control = case.replay.control
    child_thread_id = "thr_" + control.next_uuid("thr")
    (child_call,) = await case.plan(
        session_id, [{"content": "CHILD_RESULT_AFTER_HARD_RESTART"}], thread_id=child_thread_id,
    )
    parent_calls = await case.plan(session_id, [
        _tool("task", {"description": "独立完成检查并回传结果。", "subagent_type": "general-purpose"}, "restart-task"),
        {"content": "父 Thread 已提交委派。"},
        {"content": "父 Thread 已收到子结果。"},
    ])
    _create_call, _parent_ack, result_call = parent_calls
    control.arm_match("hold-delegation-result", "delegation.report.before_submit", {
        "session_id": session_id, "thread_id": parent_thread_id,
    })
    control_address = json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"])
    try:
        started = await case.client.post(
            f"/api/v1/sessions/{session_id}/messages",
            json=with_message_run_operation_id({
                "message": {"content": "创建子 Thread 并等待结果"}, "run": {},
            }),
        )
        assert started.status_code == 200, started.text
        parent_job_id = started.json()["data"]["job_id"]
        before_submit = await asyncio.to_thread(
            control.acknowledged_match, "hold-delegation-result",
        )
        assert before_submit["details"]["thread_id"] == parent_thread_id
        assert before_submit["details"]["child_execution_id"]

        session_node = await case.session_node(session_id)
        with closing(SessionControlStore(session_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            intent = store.find_initial_execution_intent_by_thread_id(child_thread_id)
            assert intent is not None and intent.state == "bound"
            assert store.get_thread_creation_record(intent.creation_idempotency_key).task_seed is not None
        assert intent.thread_id == child_thread_id
        from app.core.path_utils import get_session_path_resolver

        child_node = get_session_path_resolver(case.workspace / ".bkyd/sessions").resolve_thread_node(
            session_id, child_thread_id,
        )
        with closing(sqlite3.connect(child_node / "rollout/index.sqlite")) as connection:
            assert connection.execute(
                "SELECT outcome FROM executions WHERE execution_id=?", (intent.execution_binding_id,),
            ).fetchall() == [("completed",)]
        recovery_db = case.workspace / ".bkyd/state/workspace.sqlite"
        with closing(sqlite3.connect(recovery_db)) as connection:
            assert connection.execute(
                "SELECT 1 FROM thread_recovery_candidates WHERE session_id=? AND thread_id=?",
                (session_id, child_thread_id),
            ).fetchone() is not None

        old_pid = case.backend.process.pid
        await case.hard_restart()
        assert case.backend.process.pid != old_pid
        # 第一进程在回报提交前被 SIGKILL；放行同一 harness 中重启进程的恢复尝试。
        control_request(control_address, {"action": "release_match", "barrier_id": "hold-delegation-result"})
        await _wait_model_ready(case, result_call)

        # 重启只接收一次原结果，不重放子执行。
        assert sum(
            event["phase"] == "model.request_received" and event["operation_id"] == child_call
            for event in control.events
        ) == 1
        assert sum(
            event["phase"] == "model.request_received" and event["operation_id"] == result_call
            for event in control.events
        ) == 1
        await _wait_recovery_retired(recovery_db, session_id, child_thread_id)
        operation_id = f"result:{runtime_source_operation_digest(session_id, parent_thread_id, f'subagent-result:{intent.admission_idempotency_key}')}"
        parent_node = get_session_path_resolver(case.workspace / ".bkyd/sessions").resolve_thread_node(
            session_id, parent_thread_id,
        )
        with closing(sqlite3.connect(parent_node / "rollout/index.sqlite")) as connection:
            rows = connection.execute(
                "SELECT composer_operation_id,composer_result FROM execution_queue WHERE composer_operation_id=?",
                (operation_id,),
            ).fetchall()
            assert rows == [(operation_id, "opened")]
        case.record("delegated-result-hard-restart", {
            "before_submit": before_submit,
            "old_backend_pid": old_pid,
            "new_backend_pid": case.backend.process.pid,
            "parent_job_id": parent_job_id,
            "child_thread_id": child_thread_id,
            "child_execution_id": intent.execution_binding_id,
            "result_operation_id": operation_id,
            "result_model_call_id": result_call,
        })
    finally:
        control_request(control_address, {"action": "release_match", "barrier_id": "hold-delegation-result"})
