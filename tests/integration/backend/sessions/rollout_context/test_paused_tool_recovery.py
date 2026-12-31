"""真实 Gateway 与 Workspace 的暂停裁决和硬退出恢复，模型使用进程外控制的 HTTP 回放。"""

import asyncio
import json
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.resource_uri import thread_resource_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.integration.backend.sessions.rollout_context.test_tool_continuation_recovery import (
    _restart_during_recovery,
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
    communication_case as communication_case,  # noqa: PLC0414 — 复用真实进程与隔离工作区。
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.goal_control import goal_control_payload
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414 — 复用真实 Job 审批入口。
)

_CONTROL = "/api/v1/jobs/control"


def _received(case: CommunicationCase) -> list[str]:
    return [event["operation_id"] for event in case.replay.control.events if event["phase"] == "model.request_received"]


async def _pause(case: CommunicationCase, query: dict, *, operation_id: str | None = None) -> dict:
    response = await case.client.post(_CONTROL, params=query, json={"action": "pause", "operation_id": operation_id or uuid4().hex})
    state = response.raise_for_status().json()["data"]
    assert state["advancement_paused"] and state["pause_id"] and state["execution_id"]
    return state


async def _paused(case: CommunicationCase, query: dict, pause: dict) -> dict:
    async with asyncio.timeout(20):
        while True:
            state = (await case.client.get(_CONTROL, params=query)).raise_for_status().json()["data"]
            assert state["pause_id"] == pause["pause_id"] and state["execution_id"] == pause["execution_id"]
            if state["state"] == "paused":
                return state
            assert state["state"] == "pausing"
            await asyncio.sleep(0.05)


async def _interrupt_paused(case: CommunicationCase, query: dict, pause: dict) -> None:
    command = {"action": "interrupt", "operation_id": uuid4().hex}
    response = await case.client.post(_CONTROL, params=query, json=command)
    state = response.raise_for_status().json()["data"]
    assert state["interrupt_receipt"] == {
        "operation_id": command["operation_id"], "execution_id": pause["execution_id"],
    }
    async with asyncio.timeout(20):
        while (await case.client.get(_CONTROL, params=query)).raise_for_status().json()["data"]["state"] != "idle":
            await asyncio.sleep(0.05)
    job = (await case.client.get(f"/api/v1/jobs/{pause['job_id']}")).raise_for_status().json()["data"]
    assert job["status"] == "cancelled"


async def test_pause_and_interrupt_during_provider_retry(communication_case: CommunicationCase) -> None:
    case = communication_case
    session = await create_session(case.client, "模型退避期间控制")
    thread = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    query = {"session_id": session, "thread_id": thread}
    config = json.loads((case.workspace / ".bkyd/workspace.jsonc").read_text(encoding="utf-8"))
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    unavailable = build_cassette(
        asset_id="pause-backoff", model="e2e-stub-model", url=endpoint + "/chat/completions", status=503,
        frames=chat_completion_frames(response_id="chatcmpl-retry", model="e2e-stub-model",
            deltas=({"role": "assistant", "content": "服务暂不可用"},), finish_reason="stop"),
    )
    control = case.replay.control
    call, = control.plan_model_calls(session, thread, unavailable.raw["interactions"])
    case.planned_calls[call] = {**query, "model_call_id": call}
    phase = "model.response_ready"

    async def pause_after_response(operation_id: str) -> dict:
        await asyncio.to_thread(control.acknowledged, call, phase, 40)
        control.release(call, phase)
        pause = await _pause(case, query, operation_id=operation_id)
        assert pause["execution_id"] == accepted["execution_id"]
        # 上游返回 503，真实退避结束后原模型操作才交还在途名额。
        assert pause["state"] == "pausing"
        return await _paused(case, query, pause)

    control.arm(call, phase)
    try:
        accepted = await _send(case, session, "重试只用原请求")
        operation = uuid4().hex
        first = await pause_after_response(operation)
        assert _received(case) == [call]
        initial = case.request(call)
        control.arm(call, phase)
        resume = {"action": "resume", "expected_execution_id": first["execution_id"], "expected_pause_id": first["pause_id"]}
        resumed = await case.client.post(_CONTROL, params=query, json=resume)
        assert not resumed.raise_for_status().json()["data"]["advancement_paused"]
        replayed = await case.client.post(_CONTROL, params=query, json={"action": "pause", "operation_id": operation})
        assert not replayed.raise_for_status().json()["data"]["advancement_paused"]
        second = await pause_after_response(uuid4().hex)
        assert second["pause_id"] != first["pause_id"]
        assert (await case.client.post(_CONTROL, params=query, json=resume)).status_code == 409
        assert await _paused(case, query, second) == second
        assert _received(case) == [call, call] and case.request(call) == initial
        await _interrupt_paused(case, query, second)
        assert _received(case) == [call, call]
        case.record("retry-pauses", {"first": first, "second": second, "events": control.events})
    finally:
        control.release(call, phase)


def _approval_workspace(context, model_port, gateway_port):
    workspace = prepare_communication_workspace(context, model_port, gateway_port)
    path = workspace / ".bkyd/workspace.jsonc"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["settings"]["workspace"]["agents"]["default"]["tools"]["confirmation_required"] = ["write_file"]
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    return workspace


@pytest.mark.parametrize("communication_case", [{"prepare_workspace": _approval_workspace}], indirect=True)
@pytest.mark.parametrize("action", ["resume", "revoke", "revoke-restart", "interrupt"])
async def test_late_approval_respects_pause_and_current_authorization(
    communication_case: CommunicationCase, read_approvals, action: str,
) -> None:
    case = communication_case
    session = await create_session(case.client, "暂停后批准写入")
    path = case.workspace / "paused-write.txt"
    first, last = await case.plan(session, [
        _tool("write_file", {"file_path": path.name, "content": "获准写入"}, "pending-write"),
        {"content": "审批已结算"},
    ])
    accepted = await _send(case, session, "请等待审批后写入文件")
    query = {"session_id": session, "thread_id": accepted["thread_id"]}
    job = accepted["job_id"]
    approval, = await read_approvals(case.client, job)
    pause = await _pause(case, query)
    assert pause["execution_id"] == accepted["execution_id"]
    response = await case.client.post(f"/api/v1/jobs/{job}/approvals", json={
        "command_id": "approve-while-paused", "checkpoint_id": approval["checkpoint_id"],
        "responses": [{"approval_id": approval["approval_id"], "decisions": [
            {"tool_call_id": "pending-write", "type": "approve"},
        ]}],
    })
    assert response.raise_for_status().json()["data"]["status"] in {"accepted", "consumed"}
    await _paused(case, query, pause)
    assert _received(case) == [first] and not path.exists()
    if action == "interrupt":
        await _interrupt_paused(case, query, pause)
        assert _received(case) == [first] and not path.exists()
        return
    if action in {"revoke", "revoke-restart"}:
        revoked = await case.client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [{
            "tool_id": "write_file", "execution_enabled": False, "model_visible": False,
        }]})
        changed, = revoked.raise_for_status().json()["data"]
        assert changed["tool_id"] == "write_file" and changed["execution_enabled"] is False
    if action == "revoke-restart":
        database = case.main_thread_node(session) / "rollout/index.sqlite"
        for during_recovery in (True, False):
            if during_recovery:
                await _restart_during_recovery(case, session, accepted)
            else:
                await case.hard_restart()
            recovered = await _paused(case, query, pause)
            assert recovered["can_resume"] and recovered["job_id"] is None
            approvals = await case.client.get("/api/v1/jobs/tool-approvals", params=query)
            assert approvals.raise_for_status().json()["data"] == []
            assert _received(case) == [first] and not path.exists()
    resumed = await case.client.post(_CONTROL, params=query, json={
        "action": "resume", "expected_execution_id": pause["execution_id"], "expected_pause_id": pause["pause_id"],
    })
    assert not resumed.raise_for_status().json()["data"]["advancement_paused"]
    if action == "revoke-restart":
        # 手动继续由原暂停身份接力，不能复活旧 Job 或复用它的批准。
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            (job,), = connection.execute(
                "SELECT job_id FROM executions WHERE resumed_from_execution_id=?", (accepted["execution_id"],),
            )
            assert job != accepted["job_id"]
    await _completed(case.client, job)
    assert _received(case) == [first, last]
    result, = [item for item in case.request(last)["messages"] if item["role"] == "tool"]
    assert result["tool_call_id"] == "pending-write"
    if action == "revoke-restart":
        assert not path.exists()
        assert not _tool_results(database, first + ":tool-call:pending-write")
        assert not any(event["phase"] == "agent.tool.before_invoke" for event in case.replay.control.events)
        assert json.loads(result["content"])["error"]["code"] == "tool_not_started", result
        assert all(tool["function"]["name"] != "write_file" for tool in case.request(last)["tools"])
    elif action == "revoke":
        assert not path.exists(), result
        assert "禁用" in result["content"]
    else:
        assert path.read_text(encoding="utf-8") == "获准写入"


@pytest.mark.parametrize("communication_case", [{
    "backend_asgi_app": "tests.support.e2e_control.tool_timing_backend_app:app",
}], indirect=True)
@pytest.mark.parametrize("phase,steer", [
    pytest.param("model.transport.before_invoke", True, id="steer-before-send"),
    pytest.param("model.transport.before_invoke", False, id="before-send"),
    pytest.param("model.response_ready", False, id="after-send"),
])
async def test_pause_orders_prepared_request_and_actual_send(
    communication_case: CommunicationCase, phase: str, steer: bool,
) -> None:
    case = communication_case
    session = await create_session(case.client, "下一请求与暂停竞争")
    (case.workspace / "proof.txt").write_text("暂停工具实读", encoding="utf-8")
    first, following, last = await case.plan(session, [
        _tool("read_file", {"path": "proof.txt"}, "before"),
        _tool("read_file", {"path": "proof.txt"}, "after"),
        {"content": "已按要求处理"},
    ])
    query = {"session_id": session, "thread_id": case.planned_calls[first]["thread_id"]}
    control = case.replay.control
    control.arm(following, phase)
    try:
        accepted = await _send(case, session, "分两次读取文件")
        await asyncio.to_thread(control.acknowledged, following, phase, 40)
        # 传输层实收才证明已发送，model.before_dispatch 是独立的异步登记事件。
        sent = phase == "model.response_ready"
        expected = [first, following] if sent else [first]
        assert _received(case) == expected
        pause = await _pause(case, query)
        assert pause["execution_id"] == accepted["execution_id"]
        if sent:
            assert pause["state"] == "pausing"
        control.release(following, phase)
        stopped = await _paused(case, query, pause)
        case.record("paused-before-resume", {"accepted": pause, "stopped": stopped, "events": control.events})
        assert _received(case) == expected
        assert [event["operation_id"] for event in control.events if event["phase"] == "test.tool.business"] == [
            first + ":tool-call:before",
        ]
        owner = f"/api/v1/sessions/{session}/threads/{query['thread_id']}"
        if steer:
            steering = (await case.client.post(f"{owner}/messages", json={
                "operation_id": "skip-second-read", "message": {"content": "无需再读，直接回答"},
                "run": {"delivery": "start_or_steer_turn"},
            })).raise_for_status().json()["data"]
            assert steering["disposition"] == "pending_steering"
            assert await _paused(case, query, pause) == stopped
            assert _received(case) == [first]
        resumed = await case.client.post(_CONTROL, params=query, json={
            "action": "resume", "expected_execution_id": accepted["execution_id"], "expected_pause_id": pause["pause_id"],
        })
        assert not resumed.raise_for_status().json()["data"]["advancement_paused"]
        await _completed(case.client, accepted["job_id"])
        assert _received(case) == ([first, last] if steer else [first, following, last])
        if steer:
            receipt = await case.client.get(f"{owner}/message-submissions/skip-second-read")
            applied = receipt.raise_for_status().json()["data"]["accepted"]
            assert (applied["disposition"], applied["message_id"], applied["execution_id"]) == (
                "applied", steering["message_id"], accepted["execution_id"],
            )
            assert [entry["content"] for entry in case.request(last)["messages"] if entry["role"] == "user"].count(
                "无需再读，直接回答",
            ) == 1
        business = [event for event in control.events if event["phase"] == "test.tool.business"]
        expected_tools = [(first, "before")] if steer else [(first, "before"), (following, "after")]
        assert [event["operation_id"] for event in business] == [f"{call}:tool-call:{tool}" for call, tool in expected_tools]
        assert all(event["details"]["execution_id"] == accepted["execution_id"] for event in business)
        results = [entry for entry in case.request(last)["messages"] if entry["role"] == "tool"]
        assert [entry["tool_call_id"] for entry in results] == [tool for _, tool in expected_tools]
        assert all("暂停工具实读" in entry["content"] for entry in results)
    finally:
        control.release(following, phase)


def _checkpoint_with_result(database: Path, model_call_id: str) -> list[tuple]:
    # 只认活动分支的 messages 检查点实际引用的结果，通知和排队均不能证明已提交。
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT b.head_checkpoint_id,i.item_id FROM branches b "
            "JOIN checkpoint_channels c ON c.checkpoint_id=b.head_checkpoint_id AND c.channel_name='messages' "
            "JOIN context_view_items m ON m.view_id=c.context_view_id AND m.visible=1 "
            "JOIN item_catalog i ON i.item_id=m.item_id "
            "WHERE b.status='active' AND i.semantic_kind='tool_result' AND i.tool_call_id='wait' "
            "AND json_extract(i.projection_manifest_json,'$.projection_identity.model_call_id')=?", (model_call_id,),
        ).fetchall()


@pytest.mark.parametrize("window", ["inflight", "quiescent", "checkpoint"])
async def test_pause_hard_restart_preserves_inputs_and_results(communication_case: CommunicationCase, window: str) -> None:
    case = communication_case
    target = await create_session(case.client, "已完成的观察目标")
    target_call, = await case.plan(target, [{"content": "目标完成"}])
    target_job = await _send(case, target, "建立观察目标")
    await _completed(case.client, target_job["job_id"])
    session = await create_session(case.client, "工具执行期间暂停并强退")
    target_uri = thread_resource_uri(case.backend.workspace_id, target, target_job["thread_id"])
    batch = _tool("wait_for_thread", {"target_thread_uri": target_uri, "job_id": target_job["job_id"]}, "wait")
    if window == "inflight":
        # 同批写操作必须等前一项结束。无论暂停还是重启，目标都不应收到它。
        send = _tool("send_message_to_thread", {
            "target_thread_uri": target_uri, "delivery": "queue", "content": "禁止误发",
        }, "unstarted")
        batch["tool_calls"].append({**send["tool_calls"][0], "index": 1})
    first, continued, queued_call, goal_call, goal_final = await case.plan(session, [
        batch, {"content": "已继续原任务"}, {"content": "已完成排队消息"},
        _tool("manage_task", {"kind": "goal", "action": "complete"}, "finish-goal"),
        {"content": "目标已结算"},
    ])
    thread = case.planned_calls[first]["thread_id"]
    query = {"session_id": session, "thread_id": thread}
    root = f"/api/v1/sessions/{session}"
    owner = f"{root}/threads/{thread}"
    database = case.main_thread_node(session) / "rollout/index.sqlite"
    operation = software_tool_operation_id("wait", session, thread, first, "wait")
    wait_call = first + ":tool-call:wait"
    control = case.replay.control
    inflight = (operation, "observation.source.response_received")
    pending = (wait_call, "canonical.tool_result.before_commit")
    unstarted = first + ":tool-call:unstarted"

    async def receipt() -> dict:
        response = await case.client.get(f"{owner}/message-submissions/pause-steer")
        return response.raise_for_status().json()["data"]["accepted"]

    with ExitStack() as barriers:
        for barrier in (inflight, pending):
            control.arm(*barrier)
            barriers.callback(control.release, *barrier)
        original = await _send(case, session, "只观察一次")
        await asyncio.to_thread(control.acknowledged, *inflight, 40)
        queued_response = await case.client.post(f"{owner}/messages", json={
            "operation_id": "queued-before-crash", "message": {"content": "原队首输入"},
            "run": {"delivery": "after_execution"},
        })
        queued = queued_response.raise_for_status().json()["data"]
        queued_request = queued_response.headers["X-Request-ID"]
        assert queued_request == queued_response.json()["request_id"]
        assert queued["disposition"] == "queued"
        steering = (await case.client.post(f"{owner}/messages", json={
            "operation_id": "pause-steer", "message": {"content": "只核对已有回执"},
            "run": {"delivery": "start_or_steer_turn"},
        })).raise_for_status().json()["data"]
        assert steering["disposition"] == "pending_steering"
        pause = await _pause(case, query)
        assert (pause["execution_id"], pause["state"]) == (original["execution_id"], "pausing")
        goal = (await case.client.put(f"{root}/goal", json=await goal_control_payload(case.client, session, {
            "objective": "原任务和排队消息结算后再推进",
        }))).raise_for_status().json()["data"]["goal"]
        assert goal["status"] == "active"
        if window == "inflight":
            # 真实读写屏障已经拦住发送，不能另设会放行越序执行的测试屏障。
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
                assert connection.execute(
                    "SELECT COUNT(*) FROM item_catalog WHERE semantic_kind='tool_call' AND tool_call_id IN (?,?) "
                    "AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=?",
                    ("unstarted", unstarted, first),
                ).fetchone() == (1,)
            state = (await case.client.get(_CONTROL, params=query)).raise_for_status().json()["data"]
            assert state["state"] == "pausing"
        else:
            control.release(*inflight)
            await asyncio.to_thread(control.acknowledged, *pending, 20)
            state = await _paused(case, query, pause)
        if window == "checkpoint":
            control.release(*pending)
            async with asyncio.timeout(20):
                while not (_checkpoint_with_result(database, first) and _tool_results(database, wait_call)):
                    await asyncio.sleep(0.05)
        checkpoint = _checkpoint_with_result(database, first)
        results = _tool_results(database, wait_call)
        assert len(checkpoint) == len(results) == int(window == "checkpoint")
        if results:
            assert results[0][1:3] == ("completed", original["execution_id"])
        source = await case.session_node(session) / CONTROL_DATABASE_NAME
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as connection:
            (source_call, raw), = connection.execute(
                "SELECT json_extract(request_json,'$.envelope.source_call_id'),result_json "
                "FROM remote_observation_pages WHERE side='source'",
            )
        assert source_call == operation
        assert (raw is None) == (window == "inflight")
        observation = json.loads(raw) if raw else None
        if observation is not None:
            assert observation["status"] == "completed" and observation["observed"][0]["selector_id"] == target_job["job_id"]
        assert (await receipt())["disposition"] == "pending_steering"
        assert _received(case) == [target_call, first]
        case.record("before-crash", {"state": state, "checkpoint": checkpoint, "results": results,
                                     "observation": observation, "steering": steering, "queued": queued,
                                     "goal": goal, "events": control.events})
        await case.hard_restart()

    for restart in range(2):
        if restart:
            await case.hard_restart()
        recovered = await _paused(case, query, pause)
        assert recovered["can_resume"] and recovered["job_id"] is None
        assert _received(case) == [target_call, first]
        after = await receipt()
        assert (after["disposition"], after["message_id"], after["received_commit_id"]) == (
            "pending_steering", steering["message_id"], steering["received_commit_id"],
        )
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute("SELECT execution_id,outcome FROM executions").fetchall() == [
            (original["execution_id"], "execution_lost"),
        ]
        assert connection.execute("SELECT COUNT(*) FROM runtime_execution_wakeups").fetchone() == (0,)
        assert connection.execute(
            "SELECT composer_message_id,composer_received_commit_id FROM execution_queue "
            "WHERE phase='queued' AND job_id IS NULL ORDER BY composer_received_commit_id",
        ).fetchall() == [(row["message_id"], row["received_commit_id"]) for row in (queued, steering)]
    resume = {"action": "resume", "expected_execution_id": original["execution_id"], "expected_pause_id": pause["pause_id"]}
    resumed = (await case.client.post(_CONTROL, params=query, json=resume)).raise_for_status().json()["data"]
    assert not resumed["advancement_paused"]
    assert (await case.client.post(_CONTROL, params=query, json=resume)).status_code == 409
    opened = await wait_for_opened_message(case.client, queued)
    await _completed(case.client, opened["job_id"])
    async with asyncio.timeout(30):
        while True:
            finished = (await case.client.get(f"{root}/goal")).raise_for_status().json()["data"]["goal"]
            if finished["status"] == "complete":
                break
            await asyncio.sleep(0.05)
    assert finished["goal_id"] == goal["goal_id"]
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        (goal_job, gateway, request), = connection.execute(
            "SELECT job_id,gateway_id,request_id FROM runtime_execution_wakeups",
        )
        # 排队输入有自己的请求，只有它结算后直接触发的 Goal 接力沿用该身份。
        identities = dict(connection.execute(
            "SELECT job_id,json_extract(input_json,'$.request_id') FROM execution_queue WHERE job_id IS NOT NULL",
        ))
        assert identities[original["job_id"]] and identities[original["job_id"]] != queued_request
        assert identities[opened["job_id"]] == queued_request
        assert (gateway, request) == (case.gateway_id, queued_request)
    await _completed(case.client, goal_job)
    settled = await receipt()
    assert (settled["disposition"], settled["message_id"], settled["turn_id"]) == (
        "applied", steering["message_id"], original["turn_id"],
    )
    assert settled["execution_id"] != original["execution_id"]
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        executions = connection.execute("SELECT execution_id,resumed_from_execution_id,job_id,outcome FROM executions").fetchall()
        assert len(executions) == 4
        assert (settled["execution_id"], original["execution_id"], settled["job_id"], "completed") in executions
        assert (opened["execution_id"], None, opened["job_id"], "completed") in executions
        assert connection.execute("SELECT COUNT(*) FROM execution_queue_pause").fetchone() == (0,)
    assert _received(case) == [target_call, first, continued, queued_call, goal_call, goal_final]
    assert [event["operation_id"] for event in control.events if event["phase"] == "observation.source.before_request"] == [operation]
    assert not _tool_results(database, unstarted)
    assert not any(event["operation_id"] == unstarted and event["phase"] == "agent.tool.before_invoke"
                   for event in control.events)
    if results:
        assert _tool_results(database, wait_call) == results
    messages = case.request(continued)["messages"]
    wire = json.dumps(messages, ensure_ascii=False)
    assert wire.count("只核对已有回执") == wire.count("只观察一次") == 1
    assert "原队首输入" not in wire and original["execution_id"] in wire
    assert json.dumps(case.request(queued_call)["messages"], ensure_ascii=False).count("原队首输入") == 1
    tools = [entry for entry in messages if entry["role"] == "tool"]
    assert [entry["tool_call_id"] for entry in tools] == (["wait", "unstarted"] if window == "inflight" else ["wait"])
    if observation is not None:
        # 首次继续、排队输入和 Goal 后续各次请求都只准采用原调用已结算的那一页。
        for call in (continued, queued_call, goal_call, goal_final):
            wait, = [item for item in case.request(call)["messages"]
                     if item["role"] == "tool" and item["tool_call_id"] == "wait"]
            assert wait["content"].startswith("{"), (call, wait)
            assert json.loads(wait["content"])["result"] == observation
    if window == "inflight":
        # 等待已启动，发送尚未准入。原流的逐项证据不能把两者混为同一结局。
        assert json.loads(tools[1]["content"])["error"]["code"] == "tool_not_started"
        assert "结果未知" in tools[0]["content"]
        destination = await case.session_node(target) / CONTROL_DATABASE_NAME
        with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as connection:
            assert connection.execute("SELECT COUNT(*) FROM communication_inbox").fetchone() == (0,)
    case.record("recovered", {"state": recovered, "steering": settled, "executions": executions, "goal": finished})
