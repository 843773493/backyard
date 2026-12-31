"""真实消息准入、Agent 与模型链路在队列领取/启动窗口硬退出后恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.attachment_uploads import upload
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 — 显式注册共享 pytest fixture
)
from tests.support.e2e_control.harness import control_request
from tests.support.processes.workspace import server_pid


async def _send(case: CommunicationCase, session: str, text: str) -> dict[str, object]:
    response = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": text},
        "run": {"mode": "single_agent", "agent_id": "default", "delivery": "after_execution"},
    }))
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    return response.json()["data"]


def _state(database: Path) -> dict[str, list[dict[str, object]]]:
    # 只读真实 owner 已提交的状态；不替产品构造 acceptance、checkpoint 或队列。
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        return {name: [dict(row) for row in connection.execute(query)] for name, query in {
            "acceptances": "SELECT * FROM turn_acceptances ORDER BY created_at,turn_id",
            "turn_identity": "SELECT session_id,thread_id,turn_id,turn_ordinal,source_branch_id,"
                             "root_input_item_id,accepted_ingress_id,acceptance_idempotency_key,"
                             "initial_execution_id,created_at FROM turn_records ORDER BY turn_ordinal",
            "executions": "SELECT execution_id,session_id,thread_id,turn_id,job_id,execution_origin,"
                          "admission_idempotency_key,admission_payload_hash,accepted_ingress_id,"
                          "attempt,execution_ordinal,created_at FROM executions ORDER BY job_id",
            "queue_identity": "SELECT checkpoint_ns,job_id,execution_id,admission_commit_id,input_json,"
                              "input_hash,created_at,composer_operation_id,composer_message_id,composer_received_commit_id"
                              " FROM execution_queue ORDER BY COALESCE(composer_received_commit_id,admission_commit_id)",
            "roots": "SELECT item_id,item_sequence,turn_id,execution_id,jsonl_offset,jsonl_length FROM item_catalog "
                     "WHERE semantic_kind='user_input' ORDER BY item_sequence",
            "queue": "SELECT job_id,phase,claim_owner,claim_generation FROM execution_queue"
                     " ORDER BY COALESCE(composer_received_commit_id,admission_commit_id)",
            "outcomes": "SELECT job_id,outcome FROM executions ORDER BY job_id",
            "turns": "SELECT turn_id,status,final_item_id FROM turn_records ORDER BY turn_ordinal",
            "calls": "SELECT model_call_id,execution_id,outcome FROM model_calls ORDER BY created_at,model_call_id",
            "outputs": "SELECT item_id,execution_id,status,projection_manifest_json FROM item_catalog "
                       "WHERE semantic_kind='assistant_output' ORDER BY item_sequence",
        }.items()}


def _same_inputs(before: dict[str, list[dict[str, object]]], after: dict[str, list[dict[str, object]]]) -> None:
    for name in ("acceptances", "turn_identity", "executions", "queue_identity", "roots"):
        assert after[name] == before[name], name


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["claimed", "started"])
async def test_real_agent_recovers_original_fifo_after_queue_process_loss(
    communication_case: CommunicationCase, phase: str,
) -> None:
    case = communication_case
    control = case.replay.control
    session = await create_session(case.client, "执行队列进程恢复")
    calls = await case.plan(session, [
        {"content": "queue-head-result"}, {"content": "queue-middle-result"}, {"content": "queue-tail-result"},
    ])
    head_call, middle_call, tail_call = calls
    control.arm(head_call, "model.response_ready")
    control.arm(middle_call, "model.response_ready")
    barrier = "queue-first-generation"
    barrier_armed = False
    try:
        head = await _send(case, session, "queue-head-input")
        await asyncio.to_thread(control.acknowledged, head_call, "model.response_ready", 60)
        middle = await _send(case, session, "queue-middle-input")
        tail = await _send(case, session, "queue-tail-input")
        receipts = [head, middle, tail]
        assert all((item["disposition"], item["job_id"], item["turn_id"]) == ("queued", None, None)
                   for item in receipts[1:])
        pending = await case.client.get(f"/api/v1/sessions/{session}/pending-requests")
        assert pending.status_code == 200, pending.text
        assert [(row["message_id"], row["job_id"]) for row in pending.json()["data"]["requests"]] == [
            (item["message_id"], None) for item in receipts[1:]
        ]
        database = case.main_thread_node(session) / "rollout/index.sqlite"
        before = _state(database)
        keys = ("composer_operation_id", "composer_message_id", "composer_received_commit_id")
        original_inputs = [tuple(row[key] for key in keys) for row in before["queue_identity"]]
        assert original_inputs == [(item["operation_id"], item["message_id"], item["received_commit_id"]) for item in receipts]
        assert [row["job_id"] for row in before["queue_identity"]] == [head["job_id"], None, None]
        assert [row["phase"] for row in before["queue"]] == ["started", "queued", "queued"]
        assert len(before["acceptances"]) == len(before["executions"]) == len(before["roots"]) == 1
        control.arm_match(barrier, "execution.queue." + phase, {
            "session_id": session, "thread_id": middle["thread_id"], "claim_generation": 1,
        })
        barrier_armed = True
        control.release(head_call, "model.response_ready")
        crash = await asyncio.to_thread(control.acknowledged_match, barrier)
        assert crash["pid"] == server_pid(case.backend)
        at_crash = _state(database)
        assert [tuple(row[key] for key in keys) for row in at_crash["queue_identity"]] == original_inputs
        assert at_crash["queue_identity"][0] == before["queue_identity"][0]
        assert at_crash["queue_identity"][2] == before["queue_identity"][2]
        middle_job = crash["operation_id"]
        middle_execution, = [row for row in at_crash["executions"] if row["job_id"] == middle_job]
        assert (middle_execution["execution_id"], middle_execution["accepted_ingress_id"]) == (
            crash["details"]["execution_id"], middle["message_id"],
        )
        assert [row["phase"] for row in at_crash["queue"]] == ["terminal", phase, "queued"]
        assert [row["claim_generation"] for row in at_crash["queue"]] == [1, 1, 0]
        assert [row["model_call_id"] for row in at_crash["calls"]] == [head_call]
        assert [event for event in control.events
                if event["phase"] == "model.request_received" and event["operation_id"] == middle_call] == []
        assert not (case.replay.artifacts / (middle_call + ".json")).exists()
        assert not (case.replay.artifacts / (tail_call + ".json")).exists()
        case.record("queue-before-crash", {"receipts": receipts, "state": at_crash, "ack": crash})

        # 屏障期间不向持有 dispatch lock 的 Backend 发 HTTP；由 pytest 直接硬杀进程。
        await case.hard_restart()
        await asyncio.to_thread(control.acknowledged, middle_call, "model.response_ready", 60)
        recovered = _state(database)
        _same_inputs(at_crash, recovered)
        assert [row["phase"] for row in recovered["queue"]] == ["terminal", "started", "queued"]
        assert [row["claim_generation"] for row in recovered["queue"]] == [1, 2, 0]
        assert recovered["queue"][1]["claim_owner"] != at_crash["queue"][1]["claim_owner"]
        recovered_pid = server_pid(case.backend)
        recovered_start, = [event for event in control.events
                            if event["operation_id"] == middle_job
                            and event["phase"] == "execution.queue.started"
                            and event["pid"] == recovered_pid]
        assert recovered_start["details"]["claim_generation"] == 2
        assert recovered_start["details"]["execution_id"] == crash["details"]["execution_id"]
        assert not (case.replay.artifacts / (tail_call + ".json")).exists()
        case.record("queue-recovered-before-response", {"state": recovered, "ack": recovered_start})
        control.release(middle_call, "model.response_ready")
        # 已完成的 head 不会恢复为内存 Job；其终态沿下方 canonical owner 核验。
        dispatches = [head, await wait_for_opened_message(case.client, middle), await wait_for_opened_message(case.client, tail)]
        jobs = [dispatch["job_id"] for dispatch in dispatches]
        assert len(set(jobs)) == 3 and jobs[1] == middle_job
        for job in jobs[1:]:
            await _completed(case.client, job)
        finished = _state(database)
        assert [tuple(row[key] for key in keys) for row in finished["queue_identity"]] == original_inputs
        assert finished["queue_identity"][:2] == at_crash["queue_identity"][:2]
        for dispatch, turn in zip(dispatches, finished["turn_identity"], strict=True):
            execution, = [row for row in finished["executions"] if row["job_id"] == dispatch["job_id"]]
            assert (execution["turn_id"], turn["turn_id"], turn["thread_id"]) == (
                dispatch["turn_id"], dispatch["turn_id"], dispatch["thread_id"],
            )
            assert turn["initial_execution_id"] == execution["execution_id"] == dispatch["execution_id"]
        assert [row["phase"] for row in finished["queue"]] == ["terminal"] * 3
        assert [row["outcome"] for row in finished["outcomes"]] == ["completed"] * 3
        assert [row["status"] for row in finished["turns"]] == ["completed"] * 3
        # 最终 Item 由 Turn 记录指向现存消息组，流式块仍有自己的 Item。
        final_item_ids = {row["final_item_id"] for row in finished["turns"]}
        final_outputs = [row for row in finished["outputs"]
                         if row["item_id"] in final_item_ids]
        assert len(final_outputs) == 3
        assert [row["item_id"] for row in final_outputs] == [row["final_item_id"] for row in finished["turns"]]
        assert all(row["status"] == "completed" for row in finished["outputs"])
        assert {row["model_call_id"] for row in finished["calls"]} == set(calls)
        assert [row["outcome"] for row in finished["calls"]] == ["completed"] * 3
        assert [event["operation_id"] for event in control.events if event["phase"] == "model.response_ready"] == calls
        for index, call in enumerate(calls):
            request = case.request(call)
            expected_inputs = ["queue-head-input", "queue-middle-input", "queue-tail-input"]
            # request-only 来源也投影为 user；精确核对真实输入，并拒绝任何未来输入泄漏。
            inputs = [message["content"] for message in request["messages"]
                      if message["role"] == "user" and message["content"] in expected_inputs]
            assert inputs == expected_inputs[:index + 1]
            wire = json.dumps(request["messages"], ensure_ascii=False)
            assert all(text not in wire for text in expected_inputs[index + 1:])
            call_row, = [row for row in finished["calls"] if row["model_call_id"] == call]
            execution, = [row for row in finished["executions"] if row["job_id"] == jobs[index]]
            assert call_row["execution_id"] == execution["execution_id"]
            output, = [row for row in final_outputs if row["execution_id"] == execution["execution_id"]]
            assert output["item_id"] == finished["turns"][index]["final_item_id"]
            assert all(json.loads(row["projection_manifest_json"])["projection_identity"]["model_call_id"] == call
                       for row in finished["outputs"] if row["execution_id"] == execution["execution_id"])
        pending = await case.client.get(f"/api/v1/sessions/{session}/pending-requests")
        assert pending.status_code == 200, pending.text
        assert pending.json()["data"]["requests"] == []
        assert pending.json()["data"]["active_job_id"] is None

        # 第二次冷启动不得重新准入或重放任何已完成的模型调用。
        await case.hard_restart()
        assert _state(database) == finished
        assert [event["operation_id"] for event in control.events if event["phase"] == "model.request_received"] == calls
        history = await case.client.post(f"/api/v1/sessions/{session}/history", json={"direction": "head", "turns": 3})
        assert history.status_code == 200, history.text
        visible = history.json()["data"]["items"]
        assert [(turn["turn_id"], turn["job_id"], [message["content"] for message in turn["user_messages"]],
                 turn["final_response"]) for turn in visible] == [
            (dispatch["turn_id"], dispatch["job_id"], [f"queue-{name}-input"], f"queue-{name}-result")
            for dispatch, name in zip(dispatches, ("head", "middle", "tail"), strict=True)
        ]
        pending = await case.client.get(f"/api/v1/sessions/{session}/pending-requests")
        assert pending.status_code == 200, pending.text
        assert pending.json()["data"]["requests"] == []
        assert pending.json()["data"]["active_job_id"] is None
        assert [event["operation_id"] for event in control.events if event["phase"] == "model.response_ready"] == calls
        case.record("queue-terminal-after-second-restart", {"state": finished, "events": control.events})
    finally:
        control.release(head_call, "model.response_ready")
        control.release(middle_call, "model.response_ready")
        if barrier_armed:
            control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
                "action": "release_match", "barrier_id": barrier,
            })


@pytest.mark.asyncio
async def test_delayed_resume_cannot_reopen_a_later_pause(communication_case: CommunicationCase) -> None:
    client = communication_case.client
    created = (await client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    query = {key: created[key] for key in ("session_id", "thread_id")}
    route = "/api/v1/jobs/control"

    async def pause():
        return (await client.post(route, params=query, json={
            "action": "pause", "operation_id": uuid4().hex,
        })).raise_for_status().json()["data"]

    first = await pause()
    resume = {"action": "resume", "expected_execution_id": None, "expected_pause_id": first["pause_id"]}
    (await client.post(route, params=query, json=resume)).raise_for_status()
    second = await pause()
    assert first["execution_id"] is second["execution_id"] is None
    assert first["pause_id"] != second["pause_id"]
    assert (await client.post(route, params=query, json=resume)).status_code == 409
    assert (await client.post(route, params=query, json={"action": "resume", "expected_execution_id": None})).status_code == 422
    assert (await client.get(route, params=query)).raise_for_status().json()["data"] == second
    current = await client.post(route, params=query, json={**resume, "expected_pause_id": second["pause_id"]})
    assert current.raise_for_status().json()["data"]["state"] == "idle"


@pytest.mark.asyncio
async def test_interrupt_paused_execution_continues_queued_input(communication_case: CommunicationCase) -> None:
    case = communication_case
    session = await create_session(case.client, "暂停后打断")
    first_call, queued_call = await case.plan(session, [{"content": "当前请求"}, {"content": "排队输入结果"}])
    control = case.replay.control
    control.arm(first_call, "model.response_ready")
    try:
        first = await _send(case, session, "先暂停再打断")
        await asyncio.to_thread(control.acknowledged, first_call, "model.response_ready", 60)
        query = {"session_id": session, "thread_id": first["thread_id"]}
        paused = await case.client.post("/api/v1/jobs/control", params=query,
            json={"action": "pause", "operation_id": uuid4().hex})
        assert paused.status_code == 200, paused.text
        queued = await _send(case, session, "按默认打断策略继续处理")
        command = {"action": "interrupt", "operation_id": uuid4().hex}
        interrupted = await case.client.post("/api/v1/jobs/control", params=query, json=command)
        assert interrupted.status_code == 200, interrupted.text
        assert not interrupted.json()["data"]["advancement_paused"]
        assert interrupted.json()["data"]["interrupt_receipt"] == {
            "operation_id": command["operation_id"], "execution_id": first["execution_id"],
        }
        await _completed(case.client, (await wait_for_opened_message(case.client, queued))["job_id"])
        with sqlite3.connect(case.main_thread_node(session) / "rollout/index.sqlite") as connection:
            assert connection.execute("SELECT COUNT(*) FROM execution_queue_pause").fetchone() == (0,)
            assert connection.execute("SELECT outcome FROM executions WHERE job_id=?", (first["job_id"],)).fetchone() == ("cancelled",)
        idle = (await case.client.get("/api/v1/jobs/control", params=query)).json()["data"]
        assert idle["state"] == "idle" and not idle["can_resume"]
        initial_wire = case.request(first_call)
        successor_wire = case.request(queued_call)
        assert successor_wire["messages"][:len(initial_wire["messages"])] == initial_wire["messages"]
        assert successor_wire["tools"] == initial_wire["tools"]
        assert [event["operation_id"] for event in control.events if event["phase"] == "model.response_ready"] == [first_call, queued_call]
    finally:
        control.release(first_call, "model.response_ready")


@pytest.mark.asyncio
@pytest.mark.parametrize("for_edit", [True, False], ids=["recover", "discard"])
async def test_stopped_steering_recovers_original_input_and_attachment(
    communication_case: CommunicationCase, for_edit: bool,
) -> None:
    case = communication_case
    session = await create_session(case.client, "停止后取回原引导")
    call, = await case.plan(session, [_tool("read_file", {"path": "README.md"}, "hold-before-stop")])
    replay = case.replay.control
    tool = f"{call}:tool-call:hold-before-stop"
    phase = "canonical.tool_result.before_commit"
    replay.arm(tool, phase)
    try:
        first = await _send(case, session, "原始用户输入")
        await asyncio.to_thread(replay.acknowledged, tool, phase, 25)
        thread = first["thread_id"]
        query = {"session_id": session, "thread_id": thread}
        state = (await case.client.get("/api/v1/jobs/control", params=query)).raise_for_status().json()["data"]
        execution = state["execution_id"]
        target = f"/api/v1/sessions/{session}/threads/{thread}"
        payload = {"operation_id": "steer-receipt", "message": {
            "content": "停止后仍须保留", "attachments": [upload(b"steering attachment").model_dump(mode="json")],
        }, "run": {"delivery": "start_or_steer_turn"}}
        denied = await case.client.post(f"{target}/messages", json=payload, headers={"X-Local-Token": "invalid"})
        assert denied.status_code == 401, denied.text
        retired = await case.client.post(f"{target}/executions/{execution}/steer", json=payload)
        assert retired.status_code == 404, retired.text
        response = await case.client.post(f"{target}/messages", json=payload)
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        accepted = response.json()["data"]
        assert (accepted["session_id"], accepted["thread_id"], accepted["disposition"]) == (
            session, thread, "pending_steering",
        )
        assert accepted["job_id"] is accepted["execution_id"] is accepted["turn_id"] is None
        receipt_path = f"{target}/message-submissions/{payload['operation_id']}"
        queue_path = f"/api/v1/sessions/{session}/pending-requests?thread_id={thread}"

        async def current_receipt():
            return (await case.client.get(receipt_path)).raise_for_status().json()["data"]["accepted"]

        assert await current_receipt() == accepted
        assert (await case.client.post(f"{target}/messages", json=payload)).raise_for_status().json()["data"] == accepted
        changed = await case.client.post(f"{target}/messages", json={**payload, "run": {"delivery": "after_execution"}})
        assert changed.status_code == 409, changed.text
        pending, = (await case.client.get(queue_path)).raise_for_status().json()["data"]["requests"]
        assert pending["pending_steering"] and pending["attachments"]
        async with asyncio.TaskGroup() as interrupt:
            stopping = interrupt.create_task(case.client.post("/api/v1/jobs/control", params=query,
                json={"action": "interrupt", "operation_id": uuid4().hex}))
            try:
                async with asyncio.timeout(10):
                    while (await case.client.get(f"/api/v1/jobs/{state['job_id']}")).raise_for_status().json()["data"]["status"] != "cancelling":
                        await asyncio.sleep(0.05)
            finally:
                replay.release(tool, phase)
        stopped = stopping.result()
        assert stopped.status_code == 200, stopped.text
        async with asyncio.timeout(15):
            while (settled := await current_receipt())["disposition"] != "not_applied":
                await asyncio.sleep(0.1)
        assert settled["message_id"] == accepted["message_id"]
        assert settled["received_commit_id"] == accepted["received_commit_id"]
        assert settled["revision"] > accepted["revision"]
        await case.hard_restart()
        assert await current_receipt() == settled
        snapshot = (await case.client.get(queue_path)).raise_for_status().json()["data"]
        assert snapshot["requests"] == [] and snapshot["request_count"] == 0
        recovered, = snapshot["recoverable_inputs"]
        assert recovered["steering_not_applied"] and not recovered["pending_steering"]
        assert recovered["content"] == payload["message"]["content"]
        assert recovered["attachments"] == pending["attachments"]
        withdrawal_path = f"{target}/pending-requests/withdraw"
        selection = {"message_ids": [accepted["message_id"]]}
        async def withdraw(edit: bool):
            return await case.client.post(withdrawal_path, params={"for_edit": edit}, json=selection)

        if for_edit:
            response, other = sorted(await asyncio.gather(withdraw(True), withdraw(True)), key=lambda item: item.status_code)
            assert other.status_code == 409, other.text
        else:
            response = await withdraw(False)
        withdrawn = response.raise_for_status().json()["data"]
        assert withdrawn["outcomes"] == {accepted["message_id"]: "withdrawn"}
        assert withdrawn["snapshot"]["requests"] == []
        assert withdrawn["snapshot"]["recoverable_inputs"] == []
        assert (await current_receipt())["disposition"] == "not_applied"
        retry = await withdraw(True)
        assert retry.status_code == 409, retry.text
        submitted_again = await case.client.post(f"{target}/messages", json=payload)
        assert submitted_again.raise_for_status().json()["data"]["disposition"] == "not_applied"
        case.record("steering-stopped-and-recovered", {"accepted": accepted, "settled": settled, "request_id": response.headers["X-Request-ID"]})
    finally:
        replay.release(tool, phase)


@pytest.mark.asyncio
@pytest.mark.parametrize("graceful", [False, True])
async def test_paused_execution_survives_process_loss_and_continues_before_pending_input(
    communication_case: CommunicationCase, graceful: bool,
) -> None:
    case = communication_case
    session = await create_session(case.client, "跨重启暂停继续")
    first_call, continued_call, queued_call = await case.plan(session, [
        {"content": "退出前未完成"}, {"content": "继续原任务"}, {"content": "处理排队输入"},
    ])
    control = case.replay.control
    control.arm(first_call, "model.response_ready")
    control.arm(continued_call, "model.response_ready")
    try:
        first = await _send(case, session, "保存上下文后等待继续")
        await asyncio.to_thread(control.acknowledged, first_call, "model.response_ready", 60)
        query = {"session_id": session, "thread_id": first["thread_id"]}
        response = await case.client.get("/api/v1/jobs/control", params=query)
        original = response.json()["data"]["execution_id"]
        pause_command = {"action": "pause", "operation_id": uuid4().hex}
        paused = await case.client.post("/api/v1/jobs/control", params=query, json=pause_command)
        assert paused.status_code == 200, paused.text
        queued = await _send(case, session, "之后处理的输入")
        stream_url = f"/api/v1/sessions/{session}/turns/{first['turn_id']}/message-stream/snapshot"
        stream_query = {"thread_id": first["thread_id"]}
        original_stream = (await case.client.get(stream_url, params=stream_query)).raise_for_status().json()["data"]
        assert original_stream["stream_status"] == "open"
        if graceful:
            for endpoint in ("/api/v1/runtime/drain", "/api/v1/runtime/drain/force"):
                shutdown = await case.client.post(endpoint)
                assert shutdown.status_code == 200, shutdown.text
        await case.hard_restart()
        recovered = await case.client.get("/api/v1/jobs/control", params=query)
        assert recovered.status_code == 200, recovered.text
        state = recovered.json()["data"]
        assert (state["state"], state["execution_id"], state["job_id"], state["can_resume"]) == ("paused", original, None, True)
        recovered_stream_response = (await case.client.get(stream_url, params=stream_query)).raise_for_status()
        recovered_stream = recovered_stream_response.json()["data"]
        assert recovered_stream["turn_stream_id"] == original_stream["turn_stream_id"]
        if graceful:
            assert recovered_stream["stream_status"] in {"failed", "interrupted"}
        else:
            assert recovered_stream["stream_status"] == "failed"
            assert recovered_stream["terminal_outcome"] == "execution_lost"
            assert recovered_stream["terminal_commit_id"] > 0
            assert recovered_stream["failure"]["code"] == "execution_lost"
            assert recovered_stream["failure"]["message"]
        pending = await case.client.get(f"/api/v1/sessions/{session}/pending-requests")
        assert [(row["message_id"], row["job_id"]) for row in pending.json()["data"]["requests"]] == [
            (queued["message_id"], None),
        ]
        assert not (case.replay.artifacts / (continued_call + ".json")).exists()
        stale = await case.client.post("/api/v1/jobs/control", params=query,
                                      json={"action": "resume", "expected_execution_id": "stale", "expected_pause_id": state["pause_id"]})
        assert stale.status_code == 409, stale.text
        resumed = await case.client.post("/api/v1/jobs/control", params=query,
                                        json={"action": "resume", "expected_execution_id": original, "expected_pause_id": paused.json()["data"]["pause_id"]})
        assert resumed.status_code == 200, resumed.text
        assert not resumed.json()["data"]["advancement_paused"]
        await asyncio.to_thread(control.acknowledged, continued_call, "model.response_ready", 60)
        replay = (await case.client.post("/api/v1/jobs/control", params=query, json=pause_command)).raise_for_status().json()["data"]
        assert not replay["advancement_paused"] and replay["execution_id"] not in {None, original}
        original_steer_path = (
            f"/api/v1/sessions/{session}/threads/{first['thread_id']}/executions/{original}/steer"
        )
        refused = await case.client.post(original_steer_path, json={
            "operation_id": "stale-steer-after-resume", "message": {"content": "不能注入后继执行"},
        })
        assert refused.status_code == 404, refused.text
        control.release(continued_call, "model.response_ready")
        await _completed(case.client, (await wait_for_opened_message(case.client, queued))["job_id"])
        with sqlite3.connect(case.main_thread_node(session) / "rollout/index.sqlite") as connection:
            executions = connection.execute("SELECT execution_id,execution_origin,outcome FROM executions ORDER BY execution_ordinal").fetchall()
            assert len(executions) == 3
            assert executions[0] == (original, "turn", "execution_lost")
            assert [row[2] for row in executions[1:]] == ["completed", "completed"]
            assert connection.execute("SELECT COUNT(*) FROM turn_acceptances").fetchone() == (2,)
            assert connection.execute("SELECT COUNT(*) FROM execution_queue_pause").fetchone() == (0,)
        initial_wire = case.request(first_call)
        resumed_wire = case.request(continued_call)
        assert resumed_wire["messages"][:len(initial_wire["messages"])] == initial_wire["messages"]
        assert resumed_wire["tools"] == initial_wire["tools"]
        wire = json.dumps(resumed_wire["messages"], ensure_ascii=False)
        assert original in wire and "保存上下文后等待继续" in wire
        for request in (wire, json.dumps(case.request(queued_call)["messages"], ensure_ascii=False)):
            assert request.count("用户要求继续进程退出前暂停的任务") == 1
            assert "先核实实际状态" in request and "上一次执行异常中止" not in request
        with sqlite3.connect(case.main_thread_node(session) / "rollout/index.sqlite") as connection:
            assert connection.execute(
                "SELECT execution_id FROM item_catalog WHERE item_id LIKE 'item-checkpoint:execution_lost:%'",
            ).fetchall() == [(original,)]
        assert "之后处理的输入" not in wire and "不能注入后继执行" not in wire
        assert [event["operation_id"] for event in control.events if event["phase"] == "model.response_ready"] == [first_call, continued_call, queued_call]
        await case.hard_restart()
        idle = (await case.client.get("/api/v1/jobs/control", params=query)).json()["data"]
        assert idle["state"] == "idle" and not idle["can_resume"]
        replay_after_restart = (await case.client.post("/api/v1/jobs/control", params=query, json=pause_command)).raise_for_status().json()["data"]
        assert replay_after_restart == idle
        case.record("durable-pause", {
            "recovered": state, "executions": executions, "idle_after_second_restart": idle,
            "stream_before": original_stream, "stream_after": recovered_stream,
            "stream_request_id": recovered_stream_response.headers["X-Request-ID"],
        })
    finally:
        control.release(first_call, "model.response_ready")
        control.release(continued_call, "model.response_ready")
