"""真实 Gateway、工作区与 SDK 回放，在展示写入暂停时观察控制、请求与实际工具。"""

import asyncio
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest

from tests.integration.backend.sessions.rollout_context.generation.test_config_validation_control import (
    _wait_for_cancellation,
)
from tests.integration.backend.sessions.rollout_context.test_paused_tool_recovery import (
    _CONTROL,
    _approval_workspace,
    _pause,
    _paused,
    _received,
)
from tests.integration.backend.sessions.test_communication_observation_recovery import (
    _tool_results,
)
from tests.integration.backend.sessions.test_execution_queue_product_recovery import (
    _send,
)
from tests.support.api_helpers import create_session, wait_for_opened_message
from tests.support.communication.cases import CommunicationCase, _completed, _tool
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414
)

_BACKEND = "tests.integration.backend.sessions.rollout_context._blocked_display_app:app"
_DISPLAY = "test.display.before_commit"
_READY = "model.response_ready"


@pytest.mark.parametrize("communication_case", [{"backend_asgi_app": _BACKEND}], indirect=True)
@pytest.mark.parametrize("window", ["before_accept", "before_delta", "after_delta"])
async def test_uncommitted_delta_is_not_recovered(communication_case: CommunicationCase, window: str):
    case = communication_case
    session = await create_session(case.client, "展示尾文强退")
    text = "这段尾文没有提交"
    call, = await case.plan(session, [{"content": text}])
    control = case.replay.control
    phases = [f"test.display.{window}"]
    if window != "before_accept":
        phases.append("test.display.accepted")
    for phase in phases:
        control.arm(session, phase)
    try:
        accepted = await _send(case, session, "展示一行文字")
        for phase in phases:
            await asyncio.to_thread(control.acknowledged, session, phase, 40)
        url = f"/api/v1/sessions/{session}/turns/{accepted['turn_id']}/message-stream"
        live = (await case.client.get(url + "/snapshot")).raise_for_status().json()["data"]
        assert any(block.get("text") == text for block in live["blocks"]) == (window == "after_delta")
        terminal_ids = set()
        for _ in range(2):
            await case.hard_restart()
            state = (await case.client.get(url + "/snapshot")).raise_for_status().json()["data"]
            assert state["stream_epoch"] != live["stream_epoch"] and state["blocks"] == []
            assert (state["stream_status"], state["failure"]["code"], state["resumable"]) == (
                "failed", "execution_lost", False,
            )
            assert state["execution_id"] == accepted["execution_id"]
            terminal_ids.add(state["terminal_commit_id"])
            stale = await case.client.get(url + "/events", params={
                "stream_epoch": live["stream_epoch"], "after_seq": live["snapshot_seq"],
            })
            assert stale.status_code == 410 and stale.json()["detail"]["code"] == "message_stream_epoch_gone"
            assert _received(case) == [call]
        assert len(terminal_ids) == 1
        case.record("delta-recovery", control.events)
    finally:
        for phase in phases:
            control.release(session, phase)


@pytest.mark.parametrize("communication_case", [{"backend_asgi_app": _BACKEND}], indirect=True)
@pytest.mark.parametrize("window", ["before_terminal", "before_settle", "after_settle"])
async def test_completed_turn_survives_display_handoff(communication_case: CommunicationCase, window: str):
    case = communication_case
    session = await create_session(case.client, "终态与历史交接")
    (case.workspace / "proof.txt").write_text("只读取一次", encoding="utf-8")
    first, last = await case.plan(session, [
        _tool("read_file", {"path": "proof.txt"}, "proof"),
        {"content": "已确认原文"},
    ])
    control = case.replay.control
    phase = f"test.display.{window}"
    control.arm(session, phase)
    try:
        accepted = await _send(case, session, "读取 proof.txt 后答复")
        await asyncio.to_thread(control.acknowledged, session, phase, 40)
        terminal, = [e["details"] for e in control.events if e["phase"] == "test.display.before_terminal"]
        assert terminal["execution"] == accepted["execution_id"]
        rollout = case.main_thread_node(session) / "rollout"
        canonical = (rollout / "rollout.jsonl").read_bytes()
        tool = first + ":tool-call:proof"
        result, = _tool_results(rollout / "index.sqlite", tool)
        turn = accepted["turn_id"]
        base = f"/api/v1/sessions/{session}"
        for _ in range(2):
            await case.hard_restart()
            snapshot = (await case.client.get(
                f"{base}/turns/{turn}/message-stream/snapshot",
            )).raise_for_status().json()["data"]
            assert (snapshot["stream_status"], snapshot["terminal_commit_id"], snapshot["execution_id"]) == (
                "completed", terminal["commit"], accepted["execution_id"],
            )
            assert snapshot["blocks"] == []
            page = await case.client.post(f"{base}/history", json={"turn_ids": [turn], "include": ["final_response"]})
            item, = page.raise_for_status().json()["data"]["items"]
            assert [(part["text"], part["source"]["model_call_id"]) for part in item["response_items"]
                    if part["kind"] == "final_text"] == [("已确认原文", last)]
            assert (rollout / "rollout.jsonl").read_bytes() == canonical
            assert _tool_results(rollout / "index.sqlite", tool) == [result]
            assert _received(case) == [first, last]
            assert [e["operation_id"] for e in control.events if e["phase"] == "test.tool.business"] == [tool]
        case.record("display-handoff", control.events)
    finally:
        control.release(session, phase)


@pytest.mark.parametrize("communication_case", [{"backend_asgi_app": _BACKEND}], indirect=True)
@pytest.mark.parametrize("admitted", [False, True], ids=["replace", "finish-batch"])
async def test_steering_during_blocked_display(communication_case: CommunicationCase, admitted: bool):
    case = communication_case
    session = await create_session(case.client, "展示停滞期间引导")
    (case.workspace / "proof.txt").write_text("只读一次", encoding="utf-8")
    first, second, final = await case.plan(session, [
        _tool("read_file", {"path": "proof.txt"}, "prior"),
        _tool("read_file", {"path": "proof.txt"}, "current"),
        {"content": "按引导完成"},
    ])
    owner = f"/api/v1/sessions/{session}/threads/{case.planned_calls[first]['thread_id']}"
    control = case.replay.control
    boundary = (second + ":tool-call:current", "canonical.tool_result.before_commit") if admitted else (second, _READY)
    control.arm(first, _DISPLAY)
    control.arm(*boundary)
    control.arm(final, _READY)
    try:
        accepted = await _send(case, session, "连续读取文件")
        await asyncio.to_thread(control.acknowledged, first, _DISPLAY)
        await asyncio.to_thread(control.acknowledged, *boundary)
        assert _received(case) == [first, second]
        payload = {"operation_id": "blocked-steer", "message": {"content": "直接答复，停止继续读取"},
                   "run": {"delivery": "start_or_steer_turn"}}
        steering = (await case.client.post(f"{owner}/messages", json=payload)).raise_for_status().json()["data"]
        assert steering["disposition"] == "pending_steering"
        control.release(*boundary)
        await asyncio.to_thread(control.acknowledged, final, _READY)
        assert not any(e["phase"] == "test.display.committed" for e in control.events)
        receipt = (await case.client.get(f"{owner}/message-submissions/blocked-steer")).raise_for_status().json()["data"]["accepted"]
        assert (receipt["disposition"], receipt["message_id"], receipt["execution_id"]) == (
            "applied", steering["message_id"], accepted["execution_id"],
        )
        wire = case.request(final)["messages"]
        results = [entry for entry in wire if entry["role"] == "tool"]
        assert [entry["tool_call_id"] for entry in results] == (["prior", "current"] if admitted else ["prior"])
        assert all("只读一次" in entry["content"] for entry in results)
        assert [entry["content"] for entry in wire if entry["role"] == "user"].count(payload["message"]["content"]) == 1
        assert wire.index(results[-1]) < next(i for i, entry in enumerate(wire) if entry.get("content") == payload["message"]["content"])
        case.record("steering", receipt)
    finally:
        control.release(*boundary)
        control.release(first, _DISPLAY)
        control.release(final, _READY)
    await _completed(case.client, accepted["job_id"])
    assert _received(case) == [first, second, final]
    expected = [first + ":tool-call:prior"] + ([second + ":tool-call:current"] if admitted else [])
    assert [e["operation_id"] for e in control.events if e["phase"] == "test.tool.business"] == expected
    published = [e for e in control.events if e["phase"] == "test.display.committed"]
    assert [e["operation_id"] for e in published if e["details"]["type"] == "tool.completed"] == (
        [first, second] if admitted else [first]
    )
    case.record("events", control.events)


@pytest.mark.parametrize("communication_case", [{"backend_asgi_app": _BACKEND}], indirect=True)
async def test_interrupt_during_blocked_display_keeps_successor(communication_case: CommunicationCase):
    case = communication_case
    session = await create_session(case.client, "展示停滞时打断，重试不影响下一轮")
    (case.workspace / "proof.txt").write_text("只读取一次", encoding="utf-8")
    first, second, final = await case.plan(session, [
        _tool("read_file", {"path": "proof.txt"}, "prior"),
        _tool("write_file", {"file_path": "late.txt", "content": "迟到结果"}, "late"),
        {"content": "下一轮正常结束"},
    ])
    control = case.replay.control
    command = {"action": "interrupt", "operation_id": uuid4().hex}

    async def interrupt():
        response = await case.client.post(_CONTROL, params=query, json=command)
        return response.raise_for_status().json()["data"]

    control.arm(first, _DISPLAY)
    control.arm(second, _READY)
    control.arm(final, _READY)
    try:
        async with asyncio.TaskGroup() as tasks:
            try:
                current = await _send(case, session, "先读取文件")
                await asyncio.to_thread(control.acknowledged, first, _DISPLAY)
                await asyncio.to_thread(control.acknowledged, second, _READY)
                queued = await _send(case, session, "下一轮直接回答")
                assert queued["disposition"] == "queued"
                query = {"session_id": session, "thread_id": current["thread_id"]}
                stopping = tasks.create_task(interrupt())
                await _wait_for_cancellation(case, current["job_id"])
                assert not any(e["phase"] == "test.display.committed" for e in control.events)
            finally:
                control.release(second, _READY)
                control.release(first, _DISPLAY)
        receipt = stopping.result()["interrupt_receipt"]
        assert receipt == {"operation_id": command["operation_id"], "execution_id": current["execution_id"]}
        await asyncio.to_thread(control.acknowledged, final, _READY)
        successor = await wait_for_opened_message(case.client, queued)
        retried = await interrupt()
        assert retried["interrupt_receipt"] == receipt
        assert retried["execution_id"] == successor["execution_id"] != receipt["execution_id"]
        assert retried["job_id"] == successor["job_id"]
    finally:
        control.release(final, _READY)
    await _completed(case.client, successor["job_id"])
    assert (await case.client.get(f"/api/v1/jobs/{current['job_id']}")).raise_for_status().json()["data"]["status"] == "cancelled"
    assert _received(case) == [first, second, final] and not (case.workspace / "late.txt").exists()
    assert [e["operation_id"] for e in control.events if e["phase"] == "test.tool.business"] == [first + ":tool-call:prior"]
    case.record("interrupt", {"receipt": receipt, "retried": retried, "events": control.events})


@pytest.mark.parametrize("communication_case", [{
    "backend_asgi_app": _BACKEND, "prepare_workspace": _approval_workspace,
}], indirect=True)
@pytest.mark.parametrize("crash", [False, True], ids=["revoked", "missing-result"])
async def test_revocation_during_blocked_display(communication_case: CommunicationCase, read_approvals, crash: bool):
    case = communication_case
    session = await create_session(case.client, "展示停滞期间批准后撤权")
    path = case.workspace / "blocked-write.txt"
    first, last = await case.plan(session, [
        _tool("write_file", {"file_path": path.name, "content": "不得写入"}, "pending-write"),
        {"content": "原调用已结算"},
    ])
    control = case.replay.control
    control.arm(first, _DISPLAY)
    control.arm(last, _READY)
    try:
        accepted = await _send(case, session, "批准后复核写入资格")
        query = {"session_id": session, "thread_id": accepted["thread_id"]}
        job = accepted["job_id"]
        approval, = await read_approvals(case.client, job)
        await asyncio.to_thread(control.acknowledged, first, _DISPLAY)
        pause = await _pause(case, query)
        decision = {"command_id": "blocked-approval", "checkpoint_id": approval["checkpoint_id"],
                    "responses": [{"approval_id": approval["approval_id"], "decisions": [
                        {"tool_call_id": "pending-write", "type": "approve"},
                    ]}]}
        response = await case.client.post(f"/api/v1/jobs/{job}/approvals", json=decision)
        assert response.raise_for_status().json()["data"]["status"] in {"accepted", "consumed"}
        await _paused(case, query, pause)
        revoked = await case.client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [{
            "tool_id": "write_file", "execution_enabled": False, "model_visible": False,
        }]})
        changed, = revoked.raise_for_status().json()["data"]
        assert changed["tool_id"] == "write_file" and not changed["execution_enabled"]
        assert not path.exists() and _received(case) == [first]
        assert not any(e["phase"] == "test.display.committed" for e in control.events)
        database = case.main_thread_node(session) / "rollout/index.sqlite"
        if crash:
            for _ in range(2):
                await case.hard_restart()
                recovered = await _paused(case, query, pause)
                assert recovered["can_resume"] and recovered["job_id"] is None
                assert not _tool_results(database, first + ":tool-call:pending-write")
                assert _received(case) == [first] and not path.exists()
        resume = await case.client.post(_CONTROL, params=query, json={
            "action": "resume", "expected_execution_id": pause["execution_id"], "expected_pause_id": pause["pause_id"],
        })
        assert not resume.raise_for_status().json()["data"]["advancement_paused"]
        await asyncio.to_thread(control.acknowledged, last, _READY)
        assert not any(e["phase"] == "test.display.committed" for e in control.events)
        result, = [message for message in case.request(last)["messages"] if message["role"] == "tool"]
        assert result["tool_call_id"] == "pending-write"
        assert ("结果未知，可能已执行" if crash else "禁用") in result["content"]
        case.record("outcome", {"pause": pause, "result": result})
    finally:
        control.release(first, _DISPLAY)
        control.release(last, _READY)
    if crash:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            (job,), = connection.execute(
                "SELECT job_id FROM executions WHERE resumed_from_execution_id=?", (accepted["execution_id"],),
            )
            assert job != accepted["job_id"]
    await _completed(case.client, job)
    assert _received(case) == [first, last] and not path.exists()
    # 原地继续会先进入派发再核验当前授权。缺失结果只允许恢复原回执，不能再次派发。
    dispatches = [e["operation_id"] for e in control.events if e["phase"] == "agent.tool.before_invoke"]
    assert dispatches == ([] if crash else [first + ":tool-call:pending-write"])
    case.record("events", control.events)
