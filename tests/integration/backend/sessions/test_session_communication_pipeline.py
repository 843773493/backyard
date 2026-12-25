"""真实 Gateway/Workspace HTTP 与受控 Provider 的通信核心集成验收。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import zlib
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import commentjson
import pytest

from app.core.key_lock_pool import KEY_LOCK_SHARDS
from app.core.resource_uri import thread_resource_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.domain.itemized.runtime_wakeup import runtime_source_operation_digest
from app.gateway.federation.ports import principal_ref_for_gateway
from app.protocol.federation import (
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_TARGET_AMBIGUOUS,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
)
from tests.integration.backend.sessions.test_persistent_tasks import _configuration
from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.communication.cases import CommunicationCase, _completed, _tool
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - 显式注册共享 fixture
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - 显式注册共享 fixture
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.e2e_control.harness import control_request
from tests.support.session_navigation.http_operations import submit_navigation_operation


@pytest.mark.asyncio
async def test_thread_activity_relay_reads_cold_target_without_materializing(communication_case: CommunicationCase) -> None:
    case = communication_case
    source = await create_session(case.client, "活动查询请求者")
    target = await create_session(case.client, "未激活的活动查询目标")
    source_main = (await case.client.get(f"/api/v1/sessions/{source}/main-thread")).json()["data"]["thread_id"]
    target_main = (await case.client.get(f"/api/v1/sessions/{target}/main-thread")).json()["data"]["thread_id"]
    target_node = case.main_thread_node(target)
    rollout = target_node / "rollout/index.sqlite"
    assert not rollout.exists()
    source_address = {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                      "session_id": source, "thread_id": source_main}
    target_address = {**source_address, "session_id": target, "thread_id": target_main}
    body = {"source": source_address, "target": target_address}
    forged = await case.client.post(f"/api/v1/sessions/{target}/thread-activity",
                                   headers={"X-Backyard-Communication-Origin": case.gateway_id},
                                   json={**body, "message_scopes": ["send", "reply"]})
    assert forged.status_code == 422, forged.text
    samples = []
    for _ in range(21):
        started = perf_counter()
        response = await case.client.post("/api/gateway/federation/relay",
                                          json={"operation": "thread_activity", "target": target_address, "body": body})
        elapsed_ms = (perf_counter() - started) * 1000
        assert response.status_code == 200, response.text
        data = response.json()
        assert response.headers["X-Request-ID"] == data["request_id"]
        assert data["data"]["target"] == target_address
        assert data["data"]["execution"] is None and data["data"]["queue"] == []
        assert set(data["data"]["background_wakeups"]) == {"tasks", "tasks_truncated", "terminal_completion"}
        samples.append({"ms": elapsed_ms, "request_id": data["request_id"], "bytes": len(response.content)})
    assert not rollout.exists()
    warm_ms = sorted(sample["ms"] for sample in samples[1:])
    case.record("cold-thread-activity", {"first": samples[0], "warm": samples[1:],
                                        "warm_p95_ms": warm_ms[18], "warm_max_ms": warm_ms[-1]})
    assert samples[0]["ms"] <= 3000 and warm_ms[18] <= 500 and warm_ms[-1] <= 1500
    assert max(sample["bytes"] for sample in samples) <= 512 * 1024


@pytest.mark.asyncio
async def test_thread_activity_budget_with_history_queue_and_scheduled_wakeup(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_session = await create_session(case.client, "活动读取来源")
    target_session = await create_session(case.client, "历史与排队活动读取目标")

    async def address(session: str) -> dict[str, str]:
        result = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                "session_id": session, "thread_id": result["thread_id"]}

    async def submit(content: str) -> dict[str, object]:
        response = await case.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {"agent_id": "default"},
        }))
        return response.raise_for_status().json()["data"]

    source, target = await address(source_session), await address(target_session)
    turns = 12
    history_marker = "fixture-private-history"
    history = (history_marker + "。历史用于验证活动摘要不物化正文。") * 200
    calls = await case.plan(target_session, [{"content": f"{i}:{history}"} for i in range(turns)] + [{"content": "当前执行"}])
    for i in range(turns):
        await _completed(case.client, (await submit(f"历史第 {i} 轮"))["job_id"])
    uri = thread_resource_uri(case.backend.workspace_id, target_session, target["thread_id"])
    configuration = _configuration(uri, "queue")
    configuration["trigger"] = {"type_id": "builtin.interval", "version": "1", "interval_seconds": 3600,
                                "expression": None, "timezone": "UTC", "source_uri": None}
    task = (await case.client.post("/api/v1/persistent-tasks", json={
        "idempotency_key": "thread-activity-budget", "configuration": configuration, "enabled": True,
    })).raise_for_status().json()["data"]
    active_call = calls[-1]
    control = case.replay.control
    control.arm(active_call, "model.response_ready")
    try:
        active = (await submit("保持执行"))["job_id"]
        await asyncio.to_thread(control.acknowledged, active_call, "model.response_ready", 25)
        queued = await submit("fixture-private-queued")
        rollout = case.main_thread_node(target_session) / "rollout"
        with closing(sqlite3.connect(rollout / "index.sqlite")) as db:
            count = db.execute("SELECT COUNT(*) FROM item_catalog").fetchone()[0]
            assert count >= turns * 2
        log = rollout / "rollout.jsonl"
        size = log.stat().st_size
        assert size >= turns * len(history.encode())
        samples = []
        for _ in range(21):
            started = perf_counter()
            response = await case.client.post("/api/gateway/federation/relay", json={
                "operation": "thread_activity", "target": target, "body": {"source": source, "target": target},
            })
            body = response.raise_for_status().json()
            elapsed_ms = (perf_counter() - started) * 1000
            activity = body["data"]
            assert response.headers["X-Request-ID"] == body["request_id"]
            assert activity["target"] == target and activity["execution"]["job_id"] == active
            row, = activity["queue"]
            assert row["message_id"] == queued["message_id"]
            assert row["job_id"] is row["execution_id"] is row["turn_id"] is None
            assert row["waiting_for"] == "active_execution"
            wakeup, = activity["tasks"]
            assert wakeup["task_id"] == task["task_id"] and wakeup["delivery"] == "wake_thread" and wakeup["next_run_at"]
            assert all(value not in response.text for value in (history_marker, "fixture-private-queued", "task-original-private"))
            samples.append({"ms": elapsed_ms, "request_id": body["request_id"], "bytes": len(response.content)})
        warm = sorted(sample["ms"] for sample in samples[1:])
        p95 = warm[18]  # 20 个未筛选样本的 nearest-rank p95。
        case.record("historical-thread-activity-budget", {
            "historical_turns": turns, "canonical_items": count, "rollout_bytes": size,
            "first": samples[0], "warm": samples[1:], "warm_p50_ms": warm[9],
            "warm_p95_ms": p95, "warm_max_ms": warm[-1],
        })
        assert samples[0]["ms"] <= 3000 and p95 <= 500 and warm[-1] <= 1500
        assert max(sample["bytes"] for sample in samples) <= 512 * 1024
        assert log.stat().st_size == size
        queued_call, = await case.plan(target_session, [{"content": "排队消息处理完成"}])
    finally:
        control.release(active_call, "model.response_ready")
    await _completed(case.client, (await wait_for_opened_message(case.client, queued))["job_id"])
    assert "fixture-private-queued" in json.dumps(case.request(queued_call)["messages"])

    sends = []
    for index in range(21):
        communication_id = f"comm_{index + 1:032x}"
        started = perf_counter()
        response = await case.client.post("/api/gateway/federation/relay", json={
            "operation": "send", "target": target, "body": {
                "source": source, "target": target, "communication_id": communication_id,
                "request_id": f"warm-mailbox-send-{index}", "mailbox": True,
                "payload": {"kind": "progress", "content": f"发送测量 {index}"},
            },
        })
        elapsed_ms = (perf_counter() - started) * 1000
        body = response.raise_for_status().json()
        receipt = body["data"]
        assert response.headers["X-Request-ID"] == body["request_id"]
        assert receipt["target"] == target and receipt["communication_id"] == communication_id
        assert receipt["state"] == "target_accepted" and receipt["delivery"] == "mailbox"
        sends.append({"ms": elapsed_ms, "request_id": body["request_id"], "bytes": len(response.content)})
    warm_sends = sorted(sample["ms"] for sample in sends[1:])
    case.record("historical-thread-mailbox-send-budget", {
        "historical_turns": turns + 2, "mode": "mailbox",
        "first": sends[0], "warm": sends[1:], "warm_p95_ms": warm_sends[18], "warm_max_ms": warm_sends[-1],
    })
    assert sends[0]["ms"] <= 3000 and warm_sends[18] <= 500 and warm_sends[-1] <= 1500


@pytest.mark.asyncio
async def test_mixed_queue_keeps_manual_order_when_next_user_input_arrives(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_id = await create_session(case.client, "协作发送方")
    session_id = await create_session(case.client, "混合队列")

    async def address(session: str) -> dict[str, str]:
        data = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                "session_id": session, "thread_id": data["thread_id"]}

    async def send(content: str) -> dict[str, object]:
        response = await case.client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {"agent_id": "default"},
        }))
        return response.raise_for_status().json()["data"]

    source, target = await address(source_id), await address(session_id)
    base = f"/api/v1/sessions/{session_id}"
    order_url = f"{base}/threads/{target['thread_id']}/pending-requests/order"
    markers = ["混合队列 C", "混合队列 U1", "混合队列 U2"]
    steering_marker = "等现有执行或合法队首先开轮的协作引导"
    active_call, *queued_calls = await case.plan(session_id, [{"content": "先占用当前执行"}] + [
        {"content": f"完成 {marker}"} for marker in markers
    ])
    control = case.replay.control
    control.arm(active_call, "model.response_ready")
    try:
        active = await send("开始受控执行")
        await asyncio.to_thread(control.acknowledged, active_call, "model.response_ready", 40)
        first_user = await send(markers[1])

        async def submit_collaboration(content: str, *, steer: bool = False) -> None:
            operation = "thread_start_or_steer_turn" if steer else "send"
            (await case.client.post("/api/gateway/federation/relay", json={
                "operation": operation, "target": target, "body": {
                    "source": source, "target": target, "communication_id": "comm_" + uuid4().hex,
                    "request_id": "mixed-queue-order", "payload": {"kind": "result", "content": content},
                    **({"start_or_steer_turn": True} if steer else {}),
                },
            })).raise_for_status()

        await submit_collaboration(steering_marker, steer=True)
        async with asyncio.timeout(10):
            while True:
                waiting = (await case.client.get(f"{base}/main-thread/pending-requests")).raise_for_status().json()["data"]
                if len(waiting["requests"]) == 2:
                    break
                await asyncio.sleep(.05)
        assert waiting["requests"][0]["message_id"] == first_user["message_id"]
        steering = waiting["requests"][1]
        assert steering["pending_steering"] and not steering["reorderable"]

        await submit_collaboration(markers[0])
        async with asyncio.timeout(10):
            while True:
                initial = (await case.client.get(f"{base}/main-thread/pending-requests")).raise_for_status().json()["data"]
                if len(initial["requests"]) == 3:
                    break
                await asyncio.sleep(.05)
        first, collaboration, last = initial["requests"]
        assert first["message_id"] == first_user["message_id"]
        assert collaboration["task_trigger"] == "communication" and collaboration["reorderable"] and not collaboration["editable"]
        assert last["message_id"] == steering["message_id"]
        ordered_ids = [collaboration["message_id"], first["message_id"]]
        body = {"message_ids": ordered_ids, "expected_thread_revision": initial["thread_revision"]}
        reordered = (await case.client.put(order_url, json=body)).raise_for_status().json()["data"]
        assert [row["message_id"] for row in reordered["requests"]] == [*ordered_ids, steering["message_id"]]
        next_user = await send(markers[2])
        stale = await case.client.put(order_url, json=body)
        assert stale.status_code == 409, stale.text
        final = (await case.client.get(f"{base}/main-thread/pending-requests")).raise_for_status().json()["data"]
        ordered_ids.append(next_user["message_id"])
        assert [row["message_id"] for row in final["requests"]] == [*ordered_ids, steering["message_id"]]
        assert all(row["job_id"] is None for row in final["requests"])
        assert not any(event["operation_id"] in queued_calls for event in control.events)
    finally:
        control.release(active_call, "model.response_ready")
    await _completed(case.client, active["job_id"])
    await _completed(case.client, (await wait_for_opened_message(case.client, next_user))["job_id"])
    for index, call in enumerate(queued_calls):
        request = json.dumps(case.request(call)["messages"], ensure_ascii=False)
        assert markers[index] in request
        assert not any(marker in request for marker in markers[index + 1:])
    assert steering_marker in json.dumps(case.request(queued_calls[0])["messages"], ensure_ascii=False)
    with closing(sqlite3.connect(case.main_thread_node(session_id) / "rollout/index.sqlite")) as database:
        assert database.execute(
            "SELECT composer_message_id FROM execution_queue WHERE dispatch_order IS NOT NULL ORDER BY dispatch_order",
        ).fetchall() == [(active["message_id"],), *((message_id,) for message_id in ordered_ids)]
        adoption = database.execute(
            "SELECT steering.composer_result,root.composer_message_id FROM execution_queue steering "
            "JOIN execution_queue root ON root.execution_id=steering.composer_target_execution_id "
            "WHERE steering.composer_message_id=?", (steering["message_id"],),
        ).fetchone()
        assert adoption == ("applied", collaboration["message_id"])
    case.record("mixed-queue-manual-order", {"default": [first["message_id"], collaboration["message_id"]],
                                           "ordered_and_dispatched": ordered_ids, "stale_response": stale.status_code,
                                           "steering": steering["message_id"], "steering_adoption": adoption})


@pytest.mark.asyncio
async def test_thread_steering_respects_user_queue_and_withdrawal_scope(communication_case: CommunicationCase) -> None:
    case = communication_case
    source = await create_session(case.client, "定向发送来源")
    target = await create_session(case.client, "定向发送目标")
    source_thread = (await case.client.get(f"/api/v1/sessions/{source}/main-thread")).json()["data"]["thread_id"]
    target_thread = (await case.client.get(f"/api/v1/sessions/{target}/main-thread")).json()["data"]["thread_id"]
    source_address = {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                      "session_id": source, "thread_id": source_thread}
    target_address = {**source_address, "session_id": target, "thread_id": target_thread}
    first_call, user_call = await case.plan(target, [
        {"content": "保持原执行活动"}, {"content": "用真人根输入处理后续引导"},
    ])
    control = case.replay.control
    control.arm(first_call, "model.response_ready")
    timings = []

    async def relay(operation: str, **fields: object) -> dict[str, object]:
        started = perf_counter()
        response = await case.client.post("/api/gateway/federation/relay", json={
            "operation": operation, "target": target_address,
            "body": {"source": source_address, "target": target_address, **fields},
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert response.headers["X-Request-ID"] == body["request_id"]
        timings.append({"operation": operation, "ms": (perf_counter() - started) * 1000,
                        "request_id": body["request_id"], "bytes": len(response.content)})
        return body["data"]

    async def submit_user(content: str) -> dict[str, object]:
        response = await case.client.post(f"/api/v1/sessions/{target}/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {"agent_id": "default"},
        }))
        assert response.status_code == 200, response.text
        return response.json()["data"]

    try:
        first = await submit_user("先启动一条受控执行")
        await asyncio.to_thread(control.acknowledged, first_call, "model.response_ready", 40)
        user = await submit_user("这一条已经在队列")
        activity = await relay("thread_activity")
        execution = activity["execution"]["execution_id"]
        assert activity["queue"][0]["message_id"] == user["message_id"]
        assert activity["queue"][0]["job_id"] is None
        assert activity["can_start_or_steer_turn"]
        doomed = "comm_" + "a" * 32
        acceptance = {"request_id": "withdraw-probe", "communication_id": doomed,
                      "payload": {"content": "不应进入模型", "kind": "result"}}
        steering = await relay("thread_start_or_steer_turn", **acceptance, start_or_steer_turn=True)
        assert steering["delivery"] == "start_or_steer_turn"
        async with asyncio.timeout(10):
            while (await relay("thread_activity", communication_id=doomed)).get("disposition") != "pending_steering":
                await asyncio.sleep(.05)
        for operation, mode in (("thread_steer", "steer"), ("thread_interrupt_then_send", "interrupt_then_send")):
            refused = await case.client.post("/api/gateway/federation/relay", json={
                "operation": operation, "target": target_address,
                "body": {"source": source_address, "target": target_address, **acceptance,
                         "communication_id": "comm_" + "c" * 32,
                         "directed": {"mode": mode, "execution_id": execution, "source_execution_id": "retired"}},
            })
            assert refused.status_code in {409, 422}, refused.text
        current = await relay("thread_activity")
        assert current["execution"]["execution_id"] == execution
        assert current["queue"][0]["message_id"] == user["message_id"]
        target_node = await case.session_node(target)
        with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME, read_only=True)) as store, pytest.raises(KeyError):
            store.get_communication_inbox("comm_" + "c" * 32)
        withdrawn = await relay("thread_withdraw", communication_id=doomed)
        assert withdrawn["outcome"] == "withdrawn", withdrawn
        assert (await relay("thread_activity", communication_id=doomed))["terminal_outcome"] == "withdrawn"
        batch_member, late_message = ("comm_" + char * 32 for char in ("d", "e"))
        # 两种 ID 命中同一分片时，批次锁仍不能等自己释放。
        shard = zlib.crc32(batch_member.encode()) % KEY_LOCK_SHARDS
        batch_id = next(f"cop_{index:064x}" for index in range(1024)
                        if zlib.crc32(f"cop_{index:064x}".encode()) % KEY_LOCK_SHARDS == shard)
        await relay("send", **{**acceptance, "communication_id": batch_member})
        # 等原输入进入持久队列。活动轮结束前，普通协作项没有 Job。
        async with asyncio.timeout(10):
            while (queued_member := await relay("thread_activity", communication_id=batch_member)).get("disposition") != "queued":
                await asyncio.sleep(.05)
        assert queued_member["job_id"] is None
        phase = "communication.withdrawal.selected"
        control.arm(batch_id, phase)
        batch_request = {"mode": "all_pending", "operation_id": batch_id}
        batch = asyncio.create_task(relay("thread_withdraw", **batch_request))
        try:
            await asyncio.to_thread(control.acknowledged, batch_id, phase, 10)
            await relay("send", **{**acceptance, "communication_id": late_message})
        finally:
            control.release(batch_id, phase)
            batch_result = await batch
        assert [receipt["communication_id"] for receipt in batch_result["results"]] == [batch_member]
        finalized = await relay("thread_withdraw", **batch_request)
        assert finalized["completed"] and finalized["results"] == batch_result["results"]
        assert (await relay("thread_activity", withdrawal_id=batch_id)) == finalized
        assert (await relay("thread_activity", communication_id=late_message))["terminal_outcome"] is None
        foreign = await case.client.post("/api/gateway/federation/relay", json={
            "operation": "thread_withdraw", "target": target_address,
            "body": {"source": target_address, "target": target_address, "communication_id": late_message},
        })
        opaque = foreign.raise_for_status().json()["data"]
        assert opaque == {"communication_id": late_message, "outcome": "not_accepted"}
        assert (await relay("thread_activity", communication_id=late_message))["terminal_outcome"] is None
        latest_request = {"mode": "latest_pending", "operation_id": "cop_" + "d" * 64}
        latest = await relay("thread_withdraw", **latest_request)
        assert latest["completed"] and [(r["communication_id"], r["outcome"]) for r in latest["results"]] == [
            (late_message, "withdrawn"),
        ]
        assert await relay("thread_withdraw", **latest_request) == latest
        continued = "comm_" + "b" * 32
        params = {"request_id": "steering-probe", "communication_id": continued,
                  "payload": {"content": "等真人队首先开轮", "kind": "result"}, "start_or_steer_turn": True}
        receipt = await relay("thread_start_or_steer_turn", **params)
        assert receipt == await relay("thread_start_or_steer_turn", **params)
        assert not any(event["operation_id"] == user_call for event in control.events)
        control.release(first_call, "model.response_ready")
        await _completed(case.client, first["job_id"])
        settled = await wait_for_opened_message(case.client, user)
        await _completed(case.client, settled["job_id"])
        async with asyncio.timeout(20):
            while not (delivered := await relay("thread_activity", communication_id=continued))["job_id"]:
                await asyncio.sleep(.05)
        assert delivered["disposition"] == "applied" and delivered["job_id"] == settled["job_id"]
        request_text = json.dumps(case.request(user_call), ensure_ascii=False)
        assert "这一条已经在队列" in request_text
        assert "等真人队首先开轮" in request_text and "不应进入模型" not in request_text
        with closing(sqlite3.connect(case.main_thread_node(target) / "rollout/index.sqlite")) as db:
            assert db.execute("SELECT job_id FROM execution_queue WHERE dispatch_order IS NOT NULL ORDER BY dispatch_order").fetchall() == [
                (first["job_id"],), (settled["job_id"],),
            ]
        case.record("thread-steering-and-withdrawal", {"receipt": receipt, "withdrawn": withdrawn,
                                                      "delivered": delivered, "batch": finalized, "timings": timings})
    finally:
        control.release(first_call, "model.response_ready")


@pytest.mark.asyncio
async def test_real_gateway_steer_withdrawal_before_and_after_sealing(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_session = await create_session(case.client, "补充及撤回来源")
    target_session = await create_session(case.client, "补充及撤回目标")

    async def address(session: str) -> dict[str, str]:
        result = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                "session_id": session, "thread_id": result["thread_id"]}

    source, target = await address(source_session), await address(target_session)
    tool_call, next_call = await case.plan(target_session, [
        _tool("read_file", {"path": "README.md"}, "hold-batch"),
        {"content": "采用仍然有效的引导"},
    ])
    source_call, _ = await case.plan(source_session, [
        _tool("send_message_to_thread", {
            "target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, target["thread_id"]),
            "content": "retained-until-seal", "delivery": "queue",
        }, "default-steer"),
        {"content": "补充消息已发送"},
    ])
    control = case.replay.control
    holding = tool_call + ":tool-call:hold-batch"
    phase = "canonical.tool_result.before_commit"
    control.arm(holding, phase)

    async def relay(operation: str, **fields: object) -> dict[str, object]:
        response = await case.client.post("/api/gateway/federation/relay", json={
            "operation": operation, "target": target, "body": {"source": source, "target": target, **fields},
        })
        return response.raise_for_status().json()["data"]

    # 受理批次与条目恰好命中旧锁池的同一分片，实际 Inbox 仍须把输入交给目标 Thread。
    inbox_shard = zlib.crc32(f"inbox|{target_session}".encode()) % KEY_LOCK_SHARDS
    dropped = next(
        f"comm_{index:032x}" for index in range(1024)
        if zlib.crc32(f"comm_{index:032x}".encode()) % KEY_LOCK_SHARDS == inbox_shard
    )
    before_seal = "unsealed-steer-candidate"
    seal_phase = "context.control.before_admission"
    armed = False
    control.arm(next_call, "model.response_ready")
    control_address = json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"])
    try:
        response = await case.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
            "message": {"content": "先完成完整工具批次"}, "run": {"agent_id": "default"},
        }))
        job_id = response.raise_for_status().json()["data"]["job_id"]
        await asyncio.to_thread(control.acknowledged, holding, phase, 25)
        activity = await relay("thread_activity")
        assert activity["can_start_or_steer_turn"] and activity["execution"]["job_id"] == job_id
        execution = activity["execution"]["execution_id"]
        dropped_receipt = await relay(
            "thread_start_or_steer_turn", communication_id=dropped, request_id=dropped,
            payload={"content": "withdrawn-before-seal", "kind": "result"},
            start_or_steer_turn=True,
        )
        response = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
            "message": {"content": "发送补充"}, "run": {"agent_id": "default"},
        }))
        await _completed(case.client, response.raise_for_status().json()["data"]["job_id"])
        tool_result = case.tool_result(source_session, source_call + ":tool-call:default-steer")
        retained_acceptance = json.loads(tool_result["content"])
        retained = retained_acceptance["communication_id"]
        assert dropped_receipt["delivery"] == "start_or_steer_turn"
        assert retained_acceptance["delivery"] == "queue"
        source_node = await case.session_node(source_session)
        with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            original_send = store.find_communication_outbox_by_id(retained)
        assert original_send is not None
        assert original_send.collaboration_json is None  # 普通发送的冻结来源不需要特殊投递参数。
        for identity in (dropped, retained):
            async with asyncio.timeout(10):
                while not (state := await relay("thread_activity", communication_id=identity)).get("disposition"):
                    await asyncio.sleep(.05)
            assert state["disposition"] == ("queued" if identity == retained else "pending_steering")
        root = f"/api/v1/sessions/{target_session}"
        pending = (await case.client.get(f"{root}/pending-requests", params={"thread_id": target["thread_id"]})).raise_for_status().json()["data"]
        row = next(item for item in pending["requests"] if item["operation_id"] == retained_acceptance["admission_id"])
        assert row["steerable"] and not row["editable"]
        transfer_path = f"{root}/threads/{target['thread_id']}/pending-requests/{row['message_id']}/steer"
        transfer = {"operation_id": "test-convert-collaboration", "expected_thread_revision": pending["thread_revision"]}
        transferred = (await case.client.post(transfer_path, json=transfer)).raise_for_status().json()["data"]
        assert (transferred["operation_id"], transferred["message_id"], transferred["delivery"], transferred["disposition"]) == (
            retained_acceptance["admission_id"], row["message_id"], "start_or_steer_turn", "pending_steering",
        )
        assert (await case.client.post(transfer_path, json=transfer)).raise_for_status().json()["data"] == transferred
        with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            assert store.find_communication_outbox_by_id(retained) == original_send
        waiting = (await relay("thread_activity"))["queue"]
        assert len(waiting) == 2 and all(
            item["pending_steering"] and item["waiting_for"] == "steering_boundary" for item in waiting
        )
        # 下一次准备尚未取得封存准入；先撤回一条输入，保留另一条的原顺序。
        control.arm_match(before_seal, seal_phase, {
            "session_id": target_session, "thread_id": target["thread_id"], "kind": "tool_set",
        })
        armed = True
        control.release(holding, phase)
        old_plan = await asyncio.to_thread(control.acknowledged_match, before_seal)
        assert old_plan["details"]["session_id"] == target_session
        assert (await relay("thread_withdraw", communication_id=dropped))["outcome"] == "withdrawn"
        receipt = await relay("thread_activity", communication_id=dropped)
        assert receipt["disposition"] == "withdrawn"
        control_request(control_address, {"action": "release_match", "barrier_id": before_seal})
        await asyncio.to_thread(control.acknowledged, next_call, "model.response_ready", 25)
        retained_receipt = await relay("thread_activity", communication_id=retained)
        assert retained_receipt["disposition"] == "applied" and retained_receipt["job_id"] == job_id
        assert (await relay("thread_withdraw", communication_id=retained))["outcome"] == "already_started"
        wire = case.request(next_call)["messages"]
        assert "withdrawn-before-seal" not in json.dumps(wire)
        assert "retained-until-seal" in json.dumps(wire)
        assert sum(message["role"] == "tool" and message["tool_call_id"] == "hold-batch" for message in wire) == 1
        case.record("steer-withdrawal", {
            "unsealed": old_plan, "withdrawn": receipt, "transferred": transferred, "sealed": retained_receipt, "wire": wire,
        })
    finally:
        if armed:
            control_request(control_address, {"action": "release_match", "barrier_id": before_seal})
        control.release(holding, phase)
        control.release(next_call, "model.response_ready")
    await _completed(case.client, job_id)
    # 目标转换未改写发送方的原准入。重复提交原普通发送只返回原接收回执。
    assert await relay(
        "send", communication_id=retained, request_id=original_send.request_id,
        payload={"content": original_send.content, "kind": original_send.kind},
    ) == json.loads(original_send.latest_receipt)
    idle_call, _ = await case.plan(source_session, [
        _tool("send_message_to_thread", {
            "target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, target["thread_id"]),
            "content": "default-steer-while-idle",
        }, "default-idle"),
        {"content": "空闲目标已受理"},
    ])
    continuation, = await case.plan(target_session, [{"content": "已处理排队通信"}])
    response = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "目标已经空闲，再发送一次"}, "run": {"agent_id": "default"},
    }))
    await _completed(case.client, response.raise_for_status().json()["data"]["job_id"])
    queued = json.loads(case.tool_result(source_session, idle_call + ":tool-call:default-idle")["content"])
    assert queued["delivery"] == "start_or_steer_turn"
    async with asyncio.timeout(15):
        while not (bound := await relay("thread_activity", communication_id=queued["communication_id"]))["job_id"]:
            await asyncio.sleep(.05)
    assert bound["job_id"] != job_id and bound["execution_id"] != execution
    await _completed(case.client, bound["job_id"])
    assert "default-steer-while-idle" in json.dumps(case.request(continuation)["messages"])


@pytest.mark.asyncio
async def test_thread_steering_remains_unbound_during_pause(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_session = await create_session(case.client, "暂停期间通信来源")
    target_session = await create_session(case.client, "暂停期间通信目标")

    async def address(session: str) -> dict[str, str]:
        result = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                "session_id": session, "thread_id": result["thread_id"]}

    source, target = await address(source_session), await address(target_session)
    running_call, queued_call = await case.plan(target_session, [
        {"content": "原执行保持到恢复"}, {"content": "原执行结束后处理排队通信"},
    ])
    control = case.replay.control
    control.arm(running_call, "model.response_ready")
    params = {"session_id": target_session, "thread_id": target["thread_id"]}

    async def relay(operation: str, **fields: object):
        return await case.client.post("/api/gateway/federation/relay", json={
            "operation": operation, "target": target, "body": {"source": source, "target": target, **fields},
        })

    communication_id = "comm_" + "9" * 32
    request = {
        "communication_id": communication_id, "request_id": "thread-steer-during-pause",
        "payload": {"content": "queued-only-after-resume", "kind": "result"},
        "start_or_steer_turn": True,
    }
    try:
        running = await case.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
            "message": {"content": "先启动原执行"}, "run": {"agent_id": "default"},
        }))
        original = running.raise_for_status().json()["data"]
        await asyncio.to_thread(control.acknowledged, running_call, "model.response_ready", 25)
        snapshot = (await case.client.get("/api/v1/jobs/control", params=params)).raise_for_status().json()["data"]
        expected = {"expected_execution_id": snapshot["execution_id"]}
        paused = await case.client.post("/api/v1/jobs/control", params=params, json={"action": "pause", "operation_id": uuid4().hex})
        paused.raise_for_status()
        activity = (await relay("thread_activity")).raise_for_status().json()["data"]
        assert activity["paused"]
        receipt = (await relay("thread_start_or_steer_turn", **request)).raise_for_status().json()["data"]
        assert receipt["delivery"] == "start_or_steer_turn"
        async with asyncio.timeout(15):
            while True:
                bound = (await relay("thread_activity", communication_id=communication_id)).raise_for_status().json()["data"]
                if bound.get("disposition") == "pending_steering":
                    break
                await asyncio.sleep(.05)
        assert bound["job_id"] is None
        assert not any(event["operation_id"] == queued_call for event in control.events)
        resumed = await case.client.post("/api/v1/jobs/control", params=params, json={**expected, "action": "resume"})
        resumed.raise_for_status()
    finally:
        control.release(running_call, "model.response_ready")
    await _completed(case.client, original["job_id"])
    async with asyncio.timeout(15):
        while not (bound := (await relay("thread_activity", communication_id=communication_id)).raise_for_status().json()["data"])["job_id"]:
            await asyncio.sleep(.05)
    assert bound["disposition"] == "opened" and bound["job_id"] != original["job_id"]
    await _completed(case.client, bound["job_id"])
    assert (await relay("thread_start_or_steer_turn", **request)).raise_for_status().json()["data"] == receipt
    assert "queued-only-after-resume" not in json.dumps(case.request(running_call)["messages"])
    assert "queued-only-after-resume" in json.dumps(case.request(queued_call)["messages"])
    case.record("steer-during-pause", {"receipt": receipt, "original_job_id": original["job_id"], "queued": bound})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("communication_case", "target_withdraws"),
    [({"barrier": True}, False), ({"barrier": "before_ack"}, False), ({"barrier": "before_ack"}, True)],
    indirect=["communication_case"], ids=["no-job", "queue-accepted-before-inbox", "paused-target-composer"],
)
async def test_withdraw_before_inbox_binding_keeps_original_wait_and_restart(
    communication_case: CommunicationCase, target_withdraws: bool,
) -> None:
    case = communication_case
    source_session = await create_session(case.client, "撤回和等待来源")
    target_session = await create_session(case.client, "撤回和等待目标")

    async def address(session: str) -> dict[str, str]:
        result = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                "session_id": session, "thread_id": result["thread_id"]}

    async def submit(session: str, content: str) -> str:
        response = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {"agent_id": "default"},
        }))
        return response.raise_for_status().json()["data"]["job_id"]

    source, target = await address(source_session), await address(target_session)
    communication_id = "comm_" + "7" * 32
    wait_call, done_call = await case.plan(source_session, [
        _tool("wait_for_thread", {"target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, target["thread_id"]), "communication_id": communication_id,
                                  "timeout_seconds": 45}, "wait-withdraw"),
        {"content": "已经收到撤回终态"},
    ])
    running, = await case.plan(target_session, [{"content": "已有执行保持队列未领取"}])
    control = case.replay.control
    phase = "model.response_ready"
    control.arm(running, phase)

    async def relay(operation: str, **fields: object) -> dict[str, object]:
        response = await case.client.post("/api/gateway/federation/relay", json={
            "operation": operation, "target": target,
            "body": {"source": source, "target": target, "communication_id": communication_id, **fields},
        })
        return response.raise_for_status().json()["data"]

    try:
        active = None
        if target_withdraws:
            (await case.client.post(
                "/api/v1/jobs/control", params={"session_id": target_session, "thread_id": target["thread_id"]},
                json={"action": "pause", "operation_id": uuid4().hex},
            )).raise_for_status()
        else:
            active = await submit(target_session, "先占用目标执行")
            await asyncio.to_thread(control.acknowledged, running, phase, 20)
        acceptance = {"request_id": "withdraw-before-inbox", "payload": {"content": "禁止出现在模型请求", "kind": "result"}}
        original = await relay("send", **acceptance)
        marker = case.artifacts / ("barrier-before_ack.json" if case.barrier_stage == "before_ack" else "before-source.json")
        async with asyncio.timeout(15):
            while not marker.exists():
                await asyncio.sleep(.05)
        snapshot = json.loads(marker.read_text())
        assert snapshot["communication_id"] == communication_id
        assert (await relay("thread_activity"))["job_id"] is None
        waiting = await submit(source_session, "等待待撤回的通信")
        wait_op = software_tool_operation_id("wait", source_session, source["thread_id"], wait_call, "wait-withdraw")
        async with asyncio.timeout(15):
            while not any(event["operation_id"] == wait_op and event["phase"] == "observation.target.baseline_frozen"
                          for event in control.events):
                await asyncio.sleep(.05)
        if target_withdraws:
            root = f"/api/v1/sessions/{target_session}"
            page = (await case.client.get(f"{root}/pending-requests", params={
                "thread_id": target["thread_id"],
            })).raise_for_status().json()["data"]
            item, = page["requests"]
            assert item["operation_id"] == original["admission_id"] and item["job_id"] is None
            assert item["withdrawable"] and not item["editable"]
            path = f"{root}/threads/{target['thread_id']}/pending-requests/withdraw"
            selection = {"message_ids": [item["message_id"]]}
            refused = await case.client.post(path, params={"for_edit": True}, json=selection)
            assert refused.status_code == 409
            for _ in range(2):
                result = (await case.client.post(path, json=selection)).raise_for_status().json()["data"]
                assert result["outcomes"] == {item["message_id"]: "withdrawn"}
                assert result["snapshot"]["requests"] == []
        else:
            result = await relay("thread_withdraw")
            assert result["outcome"] == "withdrawn", result
        await _completed(case.client, waiting)
        wait, = [json.loads(message["content"]) for message in case.request(done_call)["messages"] if message["role"] == "tool"]
        assert wait["status"] == "cancelled" and wait["observed"][0]["state"] == "cancelled", wait
        control.release(running, phase)
        if active is not None:
            await _completed(case.client, active)
        else:
            assert not any(event["operation_id"] == running for event in control.events)
        await case.hard_restart()
        assert await relay("send", **acceptance) == original
        assert (await relay("thread_activity"))["terminal_outcome"] == "withdrawn"
        with closing(sqlite3.connect(case.main_thread_node(target_session) / "rollout/index.sqlite")) as db:
            rows = db.execute(
                "SELECT phase,composer_result,job_id FROM execution_queue WHERE composer_operation_id=?",
                (original["admission_id"],),
            ).fetchall()
        assert rows == ([("terminal", "withdrawn", None)] if case.barrier_stage == "before_ack" else [])
        case.record("withdraw-while-waiting", {"acceptance": original, "wait": wait, "queue": rows, "target_withdraws": target_withdraws})
    finally:
        control.release(running, phase)


@pytest.mark.asyncio
async def test_steering_recovers_original_input_before_inbox_ack(communication_case: CommunicationCase) -> None:
    case = communication_case
    source = await create_session(case.client, "引导恢复来源")
    target = await create_session(case.client, "引导恢复目标")

    async def address(session_id: str) -> dict[str, str]:
        response = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id, "session_id": session_id,
                "thread_id": response.raise_for_status().json()["data"]["thread_id"]}

    source_address, target_address = await address(source), await address(target)
    recovered_call, = await case.plan(target, [{"content": "恢复后只接收原引导"}])
    communication_id = "comm_" + "1" * 32
    request = {"operation": "thread_start_or_steer_turn", "target": target_address, "body": {
        "source": source_address, "target": target_address, "communication_id": communication_id,
        "request_id": "crash-after-input", "payload": {"content": "必须只交付一次", "kind": "result"},
        "start_or_steer_turn": True,
    }}
    control = case.replay.control
    phase = "communication.inbox.input_received"
    control.arm(communication_id, phase)
    try:
        accepted = (await case.client.post("/api/gateway/federation/relay", json=request)).raise_for_status().json()["data"]
        await asyncio.to_thread(control.acknowledged, communication_id, phase, 25)
        node = await case.session_node(target)
        with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            inbox = store.get_communication_inbox(communication_id)
        assert inbox.state == "target_accepted" and inbox.job_id is None
        assert inbox.admission_id == accepted["admission_id"]
        with closing(sqlite3.connect(case.main_thread_node(target) / "rollout/index.sqlite")) as db:
            assert db.execute("SELECT job_id,phase FROM execution_queue WHERE composer_operation_id=?",
                              (inbox.admission_id,)).fetchall() == [(None, "queued")]
        await case.hard_restart()
        replayed = (await case.client.post("/api/gateway/federation/relay", json=request)).raise_for_status().json()["data"]
        assert replayed == accepted
        async with asyncio.timeout(25):
            while True:
                activity = await case.client.post("/api/gateway/federation/relay", json={
                    "operation": "thread_activity", "target": target_address,
                    "body": {"source": source_address, "target": target_address, "communication_id": communication_id},
                })
                receipt = activity.raise_for_status().json()["data"]
                if receipt.get("disposition") == "opened":
                    break
                await asyncio.sleep(.05)
        await _completed(case.client, receipt["job_id"])
        wire = json.dumps(case.request(recovered_call)["messages"], ensure_ascii=False)
        assert wire.count("必须只交付一次") == 1
        with closing(sqlite3.connect(case.main_thread_node(target) / "rollout/index.sqlite")) as db:
            assert db.execute("SELECT job_id FROM execution_queue WHERE composer_operation_id=?",
                              (inbox.admission_id,)).fetchall() == [(receipt["job_id"],)]
        case.record("steering-received-before-inbox-ack", {"before": asdict(inbox), "after": receipt})
    finally:
        control.release(communication_id, phase)


def _prepare_workspace_without_team(context, model_port: int, gateway_port: int) -> Path:
    workspace = prepare_communication_workspace(context, model_port, gateway_port)
    path = workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(path.read_text(encoding="utf-8"))
    settings = config["settings"]["workspace"]
    settings.setdefault("plugins", {}).setdefault("runtime", {})["entries"] = [{
        "package_id": "backyard.team", "package_version": "@bundled", "plugin_id": "team", "enabled": False,
    }]
    settings.setdefault("context", {}).setdefault("resource_activation", {}).setdefault("overrides", {})["team_state"] = "model_call"
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return workspace


@pytest.mark.asyncio
@pytest.mark.usefixtures("bundled_workspace_team")
@pytest.mark.parametrize("communication_case", [{
    "trace": True, "prepare_workspace": _prepare_workspace_without_team,
}], indirect=True)
async def test_c1_real_send_worker_wait_read(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_session = await create_session(case.client, "C1 source")
    target_session = await create_session(case.client, "C1 target")
    source_main = (await case.client.get(f"/api/v1/sessions/{source_session}/main-thread")).json()["data"]["thread_id"]
    target_main = (await case.client.get(f"/api/v1/sessions/{target_session}/main-thread")).json()["data"]["thread_id"]
    teams_url = f"/api/v1/sessions/{source_session}/teams"
    teams = (await case.client.get(teams_url)).raise_for_status().json()["data"]
    assert teams["items"] == [] and teams["threads"] == []
    refused = await case.client.post(teams_url, json={"name": "当前工作区未启用团队"})
    assert refused.status_code == 409 and "未启用团队贡献" in refused.text
    catalog = (await case.client.get("/api/v1/tools")).raise_for_status().json()["data"]
    available = {tool["tool_id"] for tool in catalog}
    assert "send_message_to_thread" in available
    assert all(tool["group_id"] != "team" for tool in catalog)
    await case.plan(target_session, [{"content": "c1-target-result"}])
    first_call, = await case.plan(source_session, [_tool("send_message_to_thread", {
        "target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, target_main),
        "content": "c1-private-message", "kind": "result",
    }, "call_c1_send")])
    send_call = first_call + ":tool-call:call_c1_send"
    case.replay.control.arm(send_call, "test.tool_result.committed")
    response = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "c1-source-trigger，发送后等待并冷读目标。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    try:
        await asyncio.to_thread(case.replay.control.acknowledged, send_call, "test.tool_result.committed", 30)
        sent = case.tool_result(source_session, send_call)
        receipt = json.loads(sent["content"])
        following = await case.plan(source_session, [
            _tool("wait_for_thread", {"target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, target_main),
                  "communication_id": receipt["communication_id"], "timeout_seconds": 30}, "call_c1_wait"),
            _tool("invoke_extension_tool", {"tool_name": "read_context", "arguments": {
                "resource_identity": str(session_resource_identity(case.backend.workspace_id, target_session)),
                "uri": session_resource_uri(case.backend.workspace_id, target_session), "scope": "workspace", "view": "messages",
            }}, "call_c1_read"), {"content": "c1-source-completed"},
        ])
    finally:
        case.replay.control.release(send_call, "test.tool_result.committed")
    source_job = await _completed(case.client, response.json()["data"]["job_id"])
    tools = {message["name"]: json.loads(message["content"]) for message in case.request(following[-1])["messages"] if message["role"] == "tool"}
    results = {"receipt": tools["send_message_to_thread"], "wait": tools["wait_for_thread"], "read": tools["invoke_extension_tool"]}
    assert results["receipt"] == receipt
    case.record("c1-tool-results", results)
    assert receipt["delivery"] == "start_or_steer_turn"
    assert results["wait"]["status"] == "completed", results
    assert "c1-target-result" in json.dumps(results["read"], ensure_ascii=False), results
    source_node = await case.session_node(source_session)
    target_node = await case.session_node(target_session)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as source_store, closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as target_store:
        receipt = results["receipt"]
        inbox = target_store.get_communication_inbox(receipt["communication_id"])
        assert (inbox.source_gateway_id, inbox.source_workspace_id, inbox.source_session_id, inbox.source_thread_id) == (
            case.gateway_id, case.backend.workspace_id, source_session, source_main,
        )
        assert inbox.target_thread_id == target_main and inbox.state == "target_accepted"
        assert source_store.list_pending_communication_outboxes() == ()
        assert target_store.list_target_accepted_communication_inboxes() == ()
        assert inbox.job_id is inbox.execution_id is inbox.turn_id is None
        lease = target_store.find_lease_by_operation("communication-target|" + inbox.communication_id)
        assert lease.state == "completed"
        observed = (await case.client.post("/api/gateway/federation/relay", json={
            "operation": "thread_activity", "target": receipt["target"],
            "body": {"source": receipt["source"], "target": receipt["target"], "communication_id": inbox.communication_id},
        })).raise_for_status().json()["data"]
        assert observed["disposition"] == "opened"
        target_job = await _completed(case.client, observed["job_id"])
        case.record("c1-binding", {"inbox": asdict(inbox), "source_job": source_job, "target_job": target_job})
    database = case.main_thread_node(target_session) / "rollout/index.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT execution_origin,turn_id FROM executions").fetchall() == [("turn", observed["turn_id"])]
        assert connection.execute("SELECT turn_id FROM turn_records").fetchall() == [(observed["turn_id"],)]
        assert connection.execute("SELECT source_id,job_id FROM runtime_execution_wakeups").fetchall() == []
        assert connection.execute("SELECT composer_operation_id,job_id,composer_result FROM execution_queue").fetchall() == [
            (inbox.admission_id, observed["job_id"], "opened"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw_explicit", [False, True], ids=["explicit-adopted", "explicit-withdrawn"])
async def test_delegated_result_uses_one_report_when_explicit_steering_races_child_terminal(
    communication_case: CommunicationCase, withdraw_explicit: bool,
) -> None:
    case = communication_case
    session = await create_session(case.client, "委派显式回报与子执行结算交错")
    parent = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    child = "thr_" + case.replay.control.next_uuid("thr")
    control = case.replay.control
    child_call, _ = await case.plan(session, [
        _tool("send_message_to_thread", {
            "target_thread_id": parent, "delivery": "start_or_steer_turn", "kind": "result",
            "content": "explicit-child-report",
        }, "explicit"), {"content": "actual-child-terminal-result"},
    ], thread_id=child)
    _, parent_tail, result_call = await case.plan(session, [
        _tool("task", {"description": "运行并报告。", "subagent_type": "general-purpose"}, "create"),
        {"content": "父任务完成。"}, {"content": "已处理原委派结论。"},
    ])
    control.arm(child_call, "model.response_ready")
    control.arm(parent_tail, "model.response_ready")
    control.arm_match("hold-report-binding", "communication.inbox.claimed", {
        "session_id": session, "thread_id": parent,
    })
    control_address = json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"])
    try:
        start = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "创建子 Thread。"}, "run": {},
        }))
        parent_job = start.raise_for_status().json()["data"]["job_id"]
        await asyncio.to_thread(control.acknowledged, parent_tail, "model.response_ready", 30)
        await asyncio.to_thread(control.acknowledged, child_call, "model.response_ready", 30)
        control.release(child_call, "model.response_ready")
        claimed = await asyncio.to_thread(control.acknowledged_match, "hold-report-binding")
        communication_id = claimed["operation_id"]
        session_node = await case.session_node(session)
        with closing(SessionControlStore(session_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            intent, = store.list_initial_execution_intents()
            delegation_id = store.get_thread_creation_record(intent.creation_idempotency_key).delegation_id
            assert store.get_communication_inbox(communication_id).state == "target_accepted"
        await _completed(case.client, intent.job_id)
        if withdraw_explicit:
            address = {"session_id": session, "gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id}
            source, target = {**address, "thread_id": child}, {**address, "thread_id": parent}
            withdrawal = await case.client.post("/api/gateway/federation/relay", json={
                "operation": "thread_withdraw", "target": target,
                "body": {"source": source, "target": target, "communication_id": communication_id},
            })
            assert withdrawal.raise_for_status().json()["data"]["outcome"] == "withdrawn"
        control.release(parent_tail, "model.response_ready")
        await _completed(case.client, parent_job)
        control_request(control_address, {"action": "release_match", "barrier_id": "hold-report-binding"})
        async with asyncio.timeout(30):
            while not any(event["phase"] == "model.response_ready" and event["operation_id"] == result_call
                          for event in control.events):
                await asyncio.sleep(0.05)
        wire = json.dumps(case.request(result_call)["messages"], ensure_ascii=False)
        expected, excluded = ("actual-child-terminal-result", "explicit-child-report") if withdraw_explicit else (
            "explicit-child-report", "actual-child-terminal-result",
        )
        assert wire.count(expected) == 1 and excluded not in wire
        with closing(SessionControlStore(session_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            inbox = store.get_communication_inbox(communication_id)
            if withdraw_explicit:
                assert inbox.state == "cancelled" and inbox.terminal_outcome == "withdrawn"
        with closing(sqlite3.connect(case.main_thread_node(session) / "rollout/index.sqlite")) as db:
            digest = runtime_source_operation_digest(session, parent, f"subagent-result:{delegation_id}")
            expected_operation = f"result:{digest}" if withdraw_explicit else inbox.admission_id
            assert db.execute(
                "SELECT composer_operation_id,composer_result FROM execution_queue "
                "WHERE composer_operation_id IN (?,?)", (f"result:{digest}", inbox.admission_id),
            ).fetchall() == [(expected_operation, "opened")]
        assert sum(event["phase"] == "model.request_received" and event["operation_id"] == result_call
                   for event in control.events) == 1
    finally:
        control.release(child_call, "model.response_ready")
        control.release(parent_tail, "model.response_ready")
        control_request(control_address, {"action": "release_match", "barrier_id": "hold-report-binding"})


@pytest.mark.asyncio
@pytest.mark.usefixtures("bundled_workspace_team")
@pytest.mark.parametrize("communication_case", [{"prepare_workspace": _prepare_workspace_without_team}], indirect=True)
async def test_real_child_execution_sends_and_waits_with_durable_source_owner(
    communication_case: CommunicationCase,
) -> None:
    """从真实 task 创建 child，经原执行工具链验证 outbox 与 wait 的 source owner。"""
    case = communication_case
    source = await create_session(case.client, "child 通信来源")
    target = await create_session(case.client, "child 通信目标")
    source_main = (await case.client.get(f"/api/v1/sessions/{source}/main-thread")).json()["data"]["thread_id"]
    target_main = (await case.client.get(f"/api/v1/sessions/{target}/main-thread")).json()["data"]["thread_id"]
    child = "thr_" + case.replay.control.next_uuid("thr")
    report_call, _ = await case.plan(source, [
        _tool("send_message_to_thread", {
            "target_thread_id": source_main, "delivery": "queue", "kind": "result",
            "content": "explicit-child-final-result",
        }, "child-initial-report"),
        {"content": "child-final-text-after-report"},
    ], thread_id=child)
    _, _, parent_receives = await case.plan(source, [
        _tool("task", {"description": "初始化后等待直接消息。", "subagent_type": "general-purpose"}, "child-source-create"),
        {"content": "已创建通信 child。"}, {"content": "child 初始化汇报已处理。"},
    ])
    created = await case.client.post(f"/api/v1/sessions/{source}/messages", json=with_message_run_operation_id({
        "message": {"content": "创建一个同 Session 的持久 child，等待直接指令。"}, "run": {},
    }))
    assert created.status_code == 200, created.text
    await _completed(case.client, created.json()["data"]["job_id"])
    async with asyncio.timeout(60):
        while True:
            listing = await case.client.get(f"/api/v1/sessions/{source}/child-threads")
            assert listing.status_code == 200, listing.text
            items = [row for row in listing.json()["data"]["items"] if row["thread_id"] == child]
            if items and items[0]["report_status"] in {"completed", "completed_empty"}:
                break
            await asyncio.sleep(0.05)
    assert child != source_main
    report_receipt = json.loads(case.tool_result(source, report_call + ":tool-call:child-initial-report")["content"])
    source_node = await case.session_node(source)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as store:
        report_outbox = store.find_communication_outbox_by_id(report_receipt["communication_id"])
        assert report_outbox is not None
        child_intent, = store.list_initial_execution_intents()
        assert report_outbox.send_operation_id == f"delegated-final:{child_intent.admission_idempotency_key}"
    async with asyncio.timeout(30):
        while not any(event["phase"] == "model.response_ready" and event["operation_id"] == parent_receives
                      for event in case.replay.control.events):
            await asyncio.sleep(0.05)
    parent_prompt = json.dumps(case.request(parent_receives)["messages"], ensure_ascii=False)
    assert "explicit-child-final-result" in parent_prompt
    assert "child-final-text-after-report" not in parent_prompt
    await case.plan(target, [{"content": "目标 main 完成 child 发送的任务。"}])
    send_provider_id = "child-source-send"
    first_call, = await case.plan(source, [_tool("send_message_to_thread", {
        "target_thread_uri": thread_resource_uri(case.backend.workspace_id, target, target_main),
        "content": "来自真实 child 的唯一通信。", "kind": "result",
    }, send_provider_id)], thread_id=child)
    send_call = first_call + ":tool-call:" + send_provider_id
    case.replay.control.arm(send_call, "test.tool_result.committed")
    response = await case.client.post(f"/api/v1/sessions/{source}/threads/{child}/messages", json=with_message_run_operation_id({
        "message": {"content": "向目标发送结果，并通过原 communication 等待完成。"}, "run": {},
    }))
    assert response.status_code == 200, response.text
    accepted = response.json()["data"]
    assert accepted["thread_id"] == child
    opened = await wait_for_opened_message(case.client, accepted)
    assert opened["thread_id"] == child
    try:
        await asyncio.to_thread(case.replay.control.acknowledged, send_call, "test.tool_result.committed", 30)
        sent = case.tool_result(source, send_call)
        receipt = json.loads(sent["content"])
        following = await case.plan(source, [
            _tool("wait_for_thread", {"communication_id": receipt["communication_id"],
                  "timeout_seconds": 60}, "child-source-wait"),
            _tool("inspect_thread_activity", {"communication_id": receipt["communication_id"]}, "child-source-receipt"),
            _tool("withdraw_thread_message", {"communication_id": receipt["communication_id"]}, "child-source-withdraw"),
            {"content": "child 已确认目标完成。"},
        ], thread_id=child)
    finally:
        case.replay.control.release(send_call, "test.tool_result.committed")
    source_job = await _completed(case.client, opened["job_id"])
    assert (source_job["session_id"], source_job["thread_id"]) == (source, child)
    final_request = case.request(following[-1])
    tools = {row["name"]: json.loads(row["content"]) for row in final_request["messages"] if row["role"] == "tool"}
    assert tools["send_message_to_thread"] == receipt
    assert tools["wait_for_thread"]["status"] == "completed"
    assert tools["inspect_thread_activity"]["communication_id"] == receipt["communication_id"]
    assert tools["withdraw_thread_message"]["communication_id"] == receipt["communication_id"]
    assert tools["withdraw_thread_message"]["outcome"] in {"already_started", "already_settled"}

    def operation(kind: str, model_call: str, provider_call: str) -> str:
        preimage = json.dumps([kind, source, child, model_call, provider_call], separators=(",", ":"))
        return "cop_" + hashlib.sha256(preimage.encode()).hexdigest()

    send_operation = operation("send", first_call, send_provider_id)
    wait_operation = operation("wait", following[0], "child-source-wait")
    target_node = await case.session_node(target)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as source_store, closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as target_store:
        outbox = source_store.get_communication_outbox(send_operation)
        inbox = target_store.get_communication_inbox(receipt["communication_id"])
        assert outbox.source_thread_id == inbox.source_thread_id == child
        assert outbox.target_thread_id == inbox.target_thread_id == target_main
        assert outbox.session_id == inbox.source_session_id == source
        assert outbox.communication_id == receipt["communication_id"]
        assert outbox.target_session_id == inbox.session_id == target
        case.record("child-source-ledger", {"outbox": asdict(outbox), "inbox": asdict(inbox), "receipt": receipt})
    assert receipt["delivery"] == "start_or_steer_turn"
    assert inbox.state == "target_accepted" and inbox.job_id is None
    with closing(sqlite3.connect(case.main_thread_node(target) / "rollout/index.sqlite")) as connection:
        adoption, job_id, turn_id = connection.execute(
            "SELECT q.composer_result,q.job_id,e.turn_id FROM execution_queue q "
            "JOIN executions e ON e.execution_id=q.execution_id WHERE q.composer_operation_id=?",
            (inbox.admission_id,),
        ).fetchone()
    assert adoption == "opened"
    target_job = await _completed(case.client, job_id)
    assert target_job["thread_id"] == target_main
    assert tools["inspect_thread_activity"]["job_id"] == job_id
    assert tools["inspect_thread_activity"]["turn_id"] == turn_id
    with sqlite3.connect((source_node / CONTROL_DATABASE_NAME).as_uri() + "?mode=ro", uri=True) as connection:
        observations = [json.loads(row[0]) for row in connection.execute(
            "SELECT request_json FROM remote_observations WHERE side='source'",
        )]
        wait, = [row for row in observations if row["envelope"]["source_call_id"] == wait_operation]
        assert wait["envelope"]["source"]["thread_id"] == child
        assert wait["envelope"]["source"]["session_id"] == source
        assert wait["envelope"]["target"]["thread_id"] == target_main
        assert connection.execute("SELECT COUNT(*) FROM communication_outbox WHERE source_thread_id=?", (child,)).fetchone() == (2,)
    with sqlite3.connect((case.main_thread_node(source) / "rollout/index.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        (report_source, report_job), = connection.execute(
            "SELECT source_id,job_id FROM runtime_execution_wakeups",
        ).fetchall()
        assert report_source == report_receipt["communication_id"]
    await _completed(case.client, report_job)
    await case.hard_restart()
    with sqlite3.connect((case.main_thread_node(source) / "rollout/index.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT source_id,job_id FROM runtime_execution_wakeups").fetchall() == [
            (report_source, report_job),
        ]
    committed = [event["details"] for event in case.replay.control.events
                 if event["phase"] == "test.tool_result.committed" and event["operation_id"] in {
                     send_call, following[0] + ":tool-call:child-source-wait",
                 }]
    assert len(committed) == 2 and {(row["session_id"], row["thread_id"]) for row in committed} == {(source, child)}
    case.record("child-source-owner", {"source_main": source_main, "child": child, "target_main": target_main,
                                      "send_operation": send_operation, "wait_operation": wait_operation,
                                      "wait": wait, "committed": committed, "source_job": source_job})

    # 停用团队并重启后，回复只送到原发送的 child，不能改投 main。
    reply_marker = "回复原发送 Thread"
    child_reply, = await case.plan(source, [{"content": "原 child 已处理回复"}], thread_id=child)
    reply_call, _ = await case.plan(target, [
        _tool("send_message_to_thread", {
            "target_thread_uri": thread_resource_uri(
                case.backend.workspace_id, source, child, gateway_authority=case.gateway_id,
            ),
            "kind": "reply", "delivery": "queue",
            "reply_to_communication_id": receipt["communication_id"], "content": reply_marker,
        }, "reply-to-source-child"),
        {"content": "已回复"},
    ])
    reverse = await case.client.post(f"/api/v1/sessions/{target}/messages", json=with_message_run_operation_id({
        "message": {"content": "回复刚才的发送者。"}, "run": {},
    }))
    reverse_accepted = reverse.raise_for_status().json()["data"]
    await _completed(case.client, (await wait_for_opened_message(case.client, reverse_accepted))["job_id"])
    reverse_receipt = json.loads(case.tool_result(target, reply_call + ":tool-call:reply-to-source-child")["content"])
    async with asyncio.timeout(30):
        while True:
            with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
                reverse_inbox = store.get_communication_inbox(reverse_receipt["communication_id"])
            reverse_activity = (await case.client.post("/api/gateway/federation/relay", json={
                "operation": "thread_activity", "target": reverse_receipt["target"],
                "body": {"source": reverse_receipt["source"], "target": reverse_receipt["target"],
                         "communication_id": reverse_receipt["communication_id"]},
            })).raise_for_status().json()["data"]
            if reverse_activity["job_id"] is not None:
                break
            await asyncio.sleep(0.05)
    reverse_job = await _completed(case.client, reverse_activity["job_id"])
    assert reverse_job["thread_id"] == child and reverse_inbox.source_thread_id == target_main
    assert reverse_receipt["reply_to_communication_id"] == receipt["communication_id"]
    assert reply_marker in json.dumps(case.request(child_reply)["messages"], ensure_ascii=False)

    thread_path = f"/api/v1/sessions/{source}/threads/{child}"
    nested = "thr_" + case.replay.control.next_uuid("thr")
    report_marker = "二级委派已完成并回报原子 Thread"
    await case.plan(source, [{"content": report_marker}], thread_id=nested)
    _, _, consumes_nested_report = await case.plan(source, [
        _tool("task", {"description": "完成一次独立检查并回报。", "subagent_type": "general-purpose"}, "nested-task"),
        {"content": "已派发二级委派。"},
        {"content": "原子 Thread 已处理二级委派回报。"},
    ], thread_id=child)
    nested_submission = (await case.client.post(thread_path + "/messages", json=with_message_run_operation_id({
        "message": {"content": "从这个子 Thread 再创建一个子 Thread。"}, "run": {},
    }))).raise_for_status().json()["data"]
    await _completed(case.client, (await wait_for_opened_message(case.client, nested_submission))["job_id"])
    async with asyncio.timeout(45):
        while not any(event["phase"] == "model.response_ready" and event["operation_id"] == consumes_nested_report
                      for event in case.replay.control.events):
            await asyncio.sleep(0.05)
    consumed = json.dumps(case.request(consumes_nested_report)["messages"], ensure_ascii=False)
    assert consumed.count(report_marker) == 1
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
        nested_intent, = [intent for intent in store.list_initial_execution_intents() if intent.thread_id == nested]
        assert store.get_thread_creation_record(nested_intent.creation_idempotency_key).delegating_thread_id == child
    case.record("nested-delegation-after-restart", {
        "session_id": source, "source_thread_id": child, "target_thread_id": nested,
        "model_call_id": consumes_nested_report, "job_id": nested_intent.job_id,
    })

    selection = (await case.client.get(thread_path + "/selection")).raise_for_status().json()["data"]
    archive = {
        "archived": True, "operation_id": "op_" + case.replay.control.next_uuid("op"),
        "expected_session_node_revision": selection["session_node_revision"],
        "expected_thread_catalog_revision": selection["thread_catalog_revision"],
    }
    async with asyncio.timeout(15):
        while True:
            response = await case.client.put(thread_path + "/archival", json=archive)
            archived = response.raise_for_status().json()
            state = archived["data"]["operation"]["state"]
            if state != "running":
                break
            await asyncio.sleep(0.05)
    assert state == "committed", archived
    deleted = await submit_navigation_operation(
        case.client, "delete_session", target_node_id=source, wait_for_settlement=True,
    )
    assert deleted["state"] == "committed" and deleted["settlement"] == "settled"
    assert (await case.client.get(f"/api/v1/sessions/{target}/main-thread")).raise_for_status().json()["data"]["thread_id"] == target_main
    case.record("child-source-reverse-and-retirement", {
        "receipt": reverse_receipt, "job": reverse_job, "request_id": reverse.headers["X-Request-ID"],
        "archive": archived, "delete": deleted,
    })


@pytest.mark.asyncio
async def test_mailbox_replays_receipt_and_waits_for_canonical_consumption(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    source_session = await create_session(case.client, "信箱发送")
    target_session = await create_session(case.client, "信箱收件")

    async def address(session_id: str) -> dict[str, str]:
        response = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                **response.raise_for_status().json()["data"]}

    async def submit(session_id: str, content: str) -> str:
        response = await case.client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {},
        }))
        return response.raise_for_status().json()["data"]["job_id"]

    source, target = await address(source_session), await address(target_session)
    target_uri = thread_resource_uri(case.backend.workspace_id, target_session, target["thread_id"])
    rejected_model_call, sent_model_call, _, _ = await case.plan(source_session, [
        _tool("send_message_to_thread", {"target_thread_id": source["thread_id"],
              "content": "self-steer-must-not-be-delivered"}, "self-steer"),
        _tool("send_message_to_thread", {"target_thread_uri": target_uri, "delivery": "mailbox",
              "content": "mailbox-original-content"}, "mailbox-send"),
        _tool("send_message_to_thread", {"target_thread_uri": target_uri, "delivery": "mailbox",
              "content": "mailbox-withdrawn-content"}, "mailbox-withdraw-send"),
        {"content": "发送完毕"},
    ])
    await _completed(case.client, await submit(source_session, "发送两条信箱消息"))
    rejected = case.tool_result(source_session, rejected_model_call + ":tool-call:self-steer")
    assert "引导须发往另一个 Thread" in rejected["content"]
    first_receipt = json.loads(case.tool_result(source_session, sent_model_call + ":tool-call:mailbox-send")["content"])
    source_node = await case.session_node(source_session)
    target_node = await case.session_node(target_session)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
        first = store.find_communication_outbox_by_id(first_receipt["communication_id"])
        assert store.get_communication_outbox(software_tool_operation_id(
            "send", source_session, source["thread_id"], rejected_model_call, "self-steer",
        )) is None
    assert first is not None
    with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
        inbox = store.list_background_messages(target["thread_id"])
        keep, discard = (message.message_id for message in inbox)
        assert keep == first.communication_id
        assert first_receipt["delivery"] == "mailbox"
        assert store.list_target_accepted_communication_inboxes() == ()
    assert not (case.main_thread_node(target_session) / "rollout/index.sqlite").exists()

    async def relay(operation: str, communication_id: str, **fields: object) -> dict[str, object]:
        response = await case.client.post("/api/gateway/federation/relay", json={
            "operation": operation, "target": target,
            "body": {"source": source, "target": target, "communication_id": communication_id, **fields},
        })
        return response.raise_for_status().json()["data"]

    assert (await relay("thread_withdraw", discard))["outcome"] == "withdrawn"
    await case.hard_restart()
    replayed = await relay("send", keep, request_id=first.request_id, mailbox=True, payload={
        "kind": first.kind, "content": first.content,
    })
    assert replayed["accepted_at"] == first_receipt["accepted_at"]
    assert replayed["delivery"] == "mailbox"
    cold = await relay("thread_activity", keep)
    assert cold["state"] == "target_accepted" and cold["job_id"] is None
    assert not (case.main_thread_node(target_session) / "rollout/index.sqlite").exists()

    waiting, source_done = await case.plan(source_session, [
        _tool("wait_for_thread", {"communication_id": keep, "timeout_seconds": 25}, "mailbox-wait"),
        {"content": "已确认收件方读取"},
    ])
    sender_job = await submit(source_session, "等待信箱消费提交")
    control = case.replay.control
    wait_op = software_tool_operation_id("wait", source_session, source["thread_id"], waiting, "mailbox-wait")
    async with asyncio.timeout(15):
        while not any(event["operation_id"] == wait_op and event["phase"] == "observation.target.baseline_frozen"
                      for event in control.events):
            await asyncio.sleep(0.05)

    collector, _, done = await case.plan(target_session, [
        _tool("collect_background_messages", {"timeout_seconds": 1}, "mailbox-first-collect"),
        _tool("collect_background_messages", {"timeout_seconds": 1}, "mailbox-next-collect"),
        {"content": "读取完毕"},
    ])
    await _completed(case.client, await submit(target_session, "通过信箱读取消息"))
    await _completed(case.client, sender_job)
    model_messages = case.request(done)["messages"]
    tool_outputs = [json.loads(row["content"]) for row in model_messages if row["role"] == "tool"]
    assert [batch["messages"] for batch in tool_outputs] == [[inbox[0].model_dump(mode="json")], []]
    assert "mailbox-original-content" not in json.dumps(case.request(collector), ensure_ascii=False)
    assert "mailbox-withdrawn-content" not in json.dumps(model_messages, ensure_ascii=False)
    wait, = [json.loads(row["content"]) for row in case.request(source_done)["messages"]
             if row.get("name") == "wait_for_thread"]
    assert wait["status"] == "completed"
    settled = await relay("thread_activity", keep)
    assert settled["terminal_outcome"] == "mailbox_consumed" and settled["job_id"] is None
    assert (await relay("thread_withdraw", keep))["outcome"] == "already_settled"
    case.record("mailbox-receipts", {"acceptance": replayed, "cold": cold, "settled": settled, "wait": wait})


@pytest.mark.asyncio
async def test_main_thread_http_preserves_request_identity_and_cold_state(communication_case: CommunicationCase) -> None:
    case = communication_case
    session = await create_session(case.client, "权威 main 冷读取")
    request_id = "req-main-thread-cold-contract"
    response = await case.client.get(f"/api/v1/sessions/{session}/main-thread", headers={"X-Request-ID": request_id})
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
    node = await case.session_node(session)
    with closing(SessionControlStore(node / CONTROL_DATABASE_NAME)) as store:
        assert response.json()["data"] == {"session_id": session, "thread_id": store.get_main_thread()["thread_id"]}
        assert store.list_target_accepted_communication_inboxes() == ()
    database = case.main_thread_node(session) / "rollout/index.sqlite"
    if database.exists():
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            assert connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
    case.record("main-thread-http", {
        "body": response.json(), "request_id_header": response.headers["X-Request-ID"],
        "rollout_exists": database.exists(), "execution_count": 0,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_case", [{"barrier": True}], indirect=True)
async def test_c2_hard_restart_proactively_binds_accepted_inbox(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_session = await create_session(case.client, "C2 source")
    target_session = await create_session(case.client, "C2 target")
    source_calls = await case.plan(source_session, [
        _tool("send_message_to_thread", {"target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, case.main_thread_node(target_session).name),
              "delivery": "queue", "content": "c2-private-message"}, "call_c2_send"),
        {"content": "c2-source-accepted"},
    ])
    await case.plan(target_session, [{"content": "c2-target-recovered"}])
    response = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "c2-source-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    await _completed(case.client, response.json()["data"]["job_id"])
    receipt, = [json.loads(message["content"]) for message in case.request(source_calls[-1])["messages"] if message["role"] == "tool" and message["name"] == "send_message_to_thread"]
    results = {"receipt": receipt}
    async with asyncio.timeout(20):
        while not (case.artifacts / "before-source.json").exists():
            await asyncio.sleep(0.02)
    barrier = json.loads((case.artifacts / "before-source.json").read_text(encoding="utf-8"))
    assert barrier["state"] == "target_accepted" and barrier["job_id"] is None and barrier["execution_id"] is None
    assert barrier["communication_id"] == results["receipt"]["communication_id"]
    target_node = await case.session_node(target_session)
    with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as store:
        claimed = store.get_communication_inbox(barrier["communication_id"])
        assert claimed.state == "target_accepted" and claimed.admission_claim_generation is not None
    before = case.main_thread_node(target_session) / "rollout/index.sqlite"
    if before.exists():
        with sqlite3.connect(before.as_uri() + "?mode=ro", uri=True) as connection:
            assert connection.execute("SELECT COUNT(*) FROM runtime_execution_wakeups").fetchone()[0] == 0
    await case.hard_restart()
    # 启动 owner 必须自己结清受理；此断言之前没有任何 read/wait 请求。
    with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as store:
        inbox = store.get_communication_inbox(barrier["communication_id"])
        assert inbox.state == "target_accepted" and inbox.admission_id == barrier["admission_id"]
        assert inbox.job_id is None
        assert inbox.admission_claim_generation > claimed.admission_claim_generation
        assert store.find_lease_by_operation("communication-target|" + inbox.communication_id).state == "completed"
    observed = (await case.client.post("/api/gateway/federation/relay", json={
        "operation": "thread_activity", "target": receipt["target"],
        "body": {"source": receipt["source"], "target": receipt["target"], "communication_id": inbox.communication_id},
    })).raise_for_status().json()["data"]
    target_job = await _completed(case.client, observed["job_id"])
    resumed_calls = await case.plan(source_session, [
        _tool("wait_for_thread", {"target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, receipt["target"]["thread_id"]), "communication_id": receipt["communication_id"], "timeout_seconds": 20}, "call_c2_wait"),
        {"content": "c2-observation-completed"},
    ])
    resumed = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "c2-resume-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert resumed.status_code == 200, resumed.text
    await _completed(case.client, resumed.json()["data"]["job_id"])
    results["wait"], = [json.loads(message["content"]) for message in case.request(resumed_calls[-1])["messages"] if message["role"] == "tool" and message["name"] == "wait_for_thread"]
    assert results["wait"]["status"] == "completed", results
    with sqlite3.connect(before.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT execution_id,execution_origin,turn_id FROM executions").fetchall() == [(observed["execution_id"], "turn", observed["turn_id"])]
        assert connection.execute("SELECT turn_id FROM turn_records").fetchall() == [(observed["turn_id"],)]
        assert connection.execute("SELECT COUNT(*) FROM runtime_execution_wakeups").fetchone()[0] == 0
    case.record("c2-recovery", {"before": asdict(claimed), "after": asdict(inbox), "target_job": target_job, "tools": results})


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_case", [
    {"barrier": "after_outbox"}, {"barrier": "after_receipt"},
    {"barrier": "after_input"}, {"barrier": "before_ack", "trace": True},
], indirect=True, ids=["source-outbox", "target-acceptance-before-source-receipt", "input-before-claim", "execution-before-inbox-ack"])
async def test_communication_crash_windows_keep_original_identity(communication_case: CommunicationCase) -> None:
    """各 durable owner 之间硬杀进程，正常 startup 按原 communication/source/Job 恢复。"""
    case = communication_case
    assert case.barrier_stage is not None
    source_session = await create_session(case.client, "崩溃矩阵 source")
    target_session = await create_session(case.client, "崩溃矩阵 target")
    target_node = await case.session_node(target_session)
    target_rollout = case.main_thread_node(target_session) / "rollout"

    def target_context_snapshot():
        return target_rollout.exists(), tuple(
            (path.relative_to(target_rollout).as_posix(), path.read_bytes() if path.is_file() else None)
            for path in sorted(target_rollout.rglob("*"))
        )

    target_context_before = target_context_snapshot()
    database = target_rollout / "index.sqlite"
    if database.exists():
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            for table in ("executions", "turn_records", "runtime_execution_wakeups", "model_calls", "item_catalog"):
                assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    await case.plan(source_session, [
        _tool("send_message_to_thread", {"target_thread_uri": thread_resource_uri(case.backend.workspace_id, target_session, case.main_thread_node(target_session).name),
              "delivery": "queue", "content": "matrix-private-message"}, "call_matrix_send"),
        {"content": "matrix-source-completed"},
    ])
    target_calls = await case.plan(target_session, [{"content": "matrix-target-completed"}])
    response = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "matrix-source-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    marker_path = case.artifacts / ("barrier-" + case.barrier_stage + ".json")
    async with asyncio.timeout(40):
        while not marker_path.exists():
            await asyncio.sleep(0.02)
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    communication_id = marker["communication_id"]
    if case.barrier_stage == "after_receipt":
        target_marker_path = case.artifacts / "before-source.json"
        async with asyncio.timeout(40):
            while not target_marker_path.exists():
                await asyncio.sleep(0.02)
        target_marker = json.loads(target_marker_path.read_text(encoding="utf-8"))
        assert target_marker["communication_id"] == communication_id
        assert target_marker["state"] == "target_accepted"
        assert target_marker["job_id"] is None and target_marker["execution_id"] is None
    source_node = await case.session_node(source_session)
    target_node = await case.session_node(target_session)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as store:
        with sqlite3.connect(source_node / CONTROL_DATABASE_NAME) as connection:
            operation_id = connection.execute("SELECT send_operation_id FROM communication_outbox WHERE communication_id = ?", (communication_id,)).fetchone()[0]
        outbox = store.get_communication_outbox(operation_id)
        assert outbox.communication_id == communication_id
        source_lease = store.find_lease_by_operation("communication-source|" + outbox.send_operation_id)
        assert source_lease is not None
    if case.barrier_stage == "after_outbox":
        assert outbox.state == "accepted"
        with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as store, pytest.raises(KeyError):
            store.get_communication_inbox(communication_id)
    else:
        with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as store:
            accepted = store.get_communication_inbox(communication_id)
            assert accepted.communication_id == communication_id
        if case.barrier_stage == "after_receipt":
            assert outbox.state == "routing" and outbox.latest_receipt is None
            assert marker["receipt"]["admission_id"] == accepted.admission_id
            assert accepted.state == "target_accepted"
            assert accepted.job_id is None and accepted.execution_id is None
            # acceptance 不物化 cold owner；已存在的 rollout 目录及原字节也不能改变。
            assert target_context_snapshot() == target_context_before
        else:
            assert accepted.state == "target_accepted" and accepted.job_id is None
            await _completed(case.client, response.json()["data"]["job_id"])
            database = case.main_thread_node(target_session) / "rollout/index.sqlite"
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
                assert connection.execute("SELECT COUNT(*) FROM runtime_execution_wakeups").fetchone()[0] == 0
                if case.barrier_stage == "after_input":
                    assert connection.execute("SELECT job_id,execution_id,phase FROM execution_queue WHERE composer_operation_id=?",
                                              (accepted.admission_id,)).fetchall() == [(None, None, "queued")]
                    assert connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
                    assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0
            if case.barrier_stage == "before_ack":
                await _completed(case.client, marker["input"]["job_id"])
    await case.hard_restart()
    # 恢复 owner 主动收敛；此前和此循环中都没有 read/wait 调用。
    async with asyncio.timeout(40):
        while True:
            with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as store:
                recovered_outbox = store.get_communication_outbox(outbox.send_operation_id)
            with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as store:
                try:
                    recovered_inbox = store.get_communication_inbox(communication_id)
                    target_lease = store.find_lease_by_operation("communication-target|" + communication_id)
                except KeyError:
                    recovered_inbox = None
                    target_lease = None
            if recovered_outbox.state == "target_accepted" and target_lease is not None and target_lease.state == "completed":
                break
            await asyncio.sleep(0.02)
    assert recovered_outbox.payload_hash == outbox.payload_hash
    assert recovered_inbox.payload_hash == outbox.payload_hash
    receipt = json.loads(recovered_outbox.latest_receipt)
    assert receipt["admission_id"] == recovered_inbox.admission_id
    assert recovered_inbox.job_id is None
    database = case.main_thread_node(target_session) / "rollout/index.sqlite"
    async with asyncio.timeout(40):
        while True:
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
                adopted = connection.execute(
                    "SELECT e.job_id,e.execution_id,e.turn_id,e.outcome,q.composer_root_assembly_id "
                    "FROM execution_queue q JOIN executions e USING(execution_id) WHERE q.composer_operation_id=?",
                    (recovered_inbox.admission_id,),
                ).fetchone()
            if adopted is not None and adopted[3] != "unknown":
                job_id, execution_id, turn_id, outcome, assembly_id = adopted
                assert outcome == "completed", outcome
                assert assembly_id is not None
                break
            await asyncio.sleep(0.02)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as store:
        recovered_lease = store.find_lease_by_operation("communication-source|" + outbox.send_operation_id)
        assert recovered_lease.lease_id == source_lease.lease_id
        assert recovered_lease.fencing_token == source_lease.fencing_token
        assert recovered_lease.state == "completed"
    for node, table in ((source_node, "communication_outbox"), (target_node, "communication_inbox")):
        with sqlite3.connect(node / CONTROL_DATABASE_NAME) as connection:
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    with sqlite3.connect((case.main_thread_node(target_session) / "rollout/index.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT execution_id,execution_origin,turn_id FROM executions").fetchall() == [(execution_id, "turn", turn_id)]
        assert connection.execute("SELECT turn_id FROM turn_records").fetchall() == [(turn_id,)]
        assert connection.execute("SELECT COUNT(*) FROM runtime_execution_wakeups").fetchone()[0] == 0
    if case.barrier_stage == "before_ack":
        assert (job_id, execution_id) == (marker["input"]["job_id"], marker["input"]["execution_id"])
    assert "matrix-private-message" in json.dumps(case.request(target_calls[-1])["messages"], ensure_ascii=False)
    case.record("crash-window", {"stage": case.barrier_stage, "marker": marker, "source_before": asdict(outbox), "source_after": asdict(recovered_outbox), "target_after": asdict(recovered_inbox), "target_execution_outcome": outcome})


@pytest.mark.asyncio
async def test_c3_real_reverse_channel_question_and_reply(communication_triad) -> None:
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, target = nodes["b"], nodes["c"]
    source_session = await create_session(source.client, "C3 B source")
    target_session = await create_session(target.client, "C3 C target")
    source_main = (await source.client.get(f"/api/v1/sessions/{source_session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    target_main = (await target.client.get(f"/api/v1/sessions/{target_session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    control = case.replay.control
    control.arm_match("c3-target", "thread.runtime.acquired", {"session_id": target_session})
    first_call, = await case.plan(source, source_session, [_tool("send_message_to_thread", {
        "target_thread_uri": thread_resource_uri(target.workspace_id, target_session, target_main, gateway_authority=target.gateway_id),
        "kind": "question", "delivery": "queue", "content": "c3-question",
    }, "call_c3_question")])
    question_call = first_call + ":tool-call:call_c3_question"
    control.arm(question_call, "test.tool_result.committed")
    accepted = await source.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "c3-source-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    try:
        await asyncio.to_thread(control.acknowledged, question_call, "test.tool_result.committed", 30)
        question_receipt = json.loads(case.tool_result(source_session, question_call)["content"])
        reply_target_uri = thread_resource_uri(source.workspace_id, source_session, source_main, gateway_authority=source.gateway_id)
        target_calls = await case.plan(target, target_session, [
            {"content": "这条普通正文不会投递给提问方"},
            _tool("send_message_to_thread", {
                "target_thread_uri": reply_target_uri,
                "kind": "reply", "delivery": "queue", "reply_to_communication_id": question_receipt["communication_id"],
                "content": "c3-reply-from-C",
            }, "call_c3_reply"), {"content": "c3-C-completed"},
        ])
        source_calls = await case.plan(source, source_session, [
            _tool("wait_for_thread", {"target_thread_uri": thread_resource_uri(target.workspace_id, target_session, question_receipt["target"]["thread_id"], gateway_authority=target.gateway_id),
                  "communication_id": question_receipt["communication_id"], "timeout_seconds": 30}, "call_c3_wait"),
            {"content": "c3-B-source-completed"}, {"content": "c3-B-reply-seen"},
        ])
    finally:
        control_request(json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"]), {"action": "release_match", "barrier_id": "c3-target"})
        control.release(question_call, "test.tool_result.committed")
    source_job = await _completed(source.client, accepted.json()["data"]["job_id"])
    results = {
        "question": question_receipt,
        "reply": json.loads(case.tool_result(target_session, target_calls[1] + ":tool-call:call_c3_reply")["content"]),
        "wait": json.loads(case.tool_result(source_session, source_calls[0] + ":tool-call:call_c3_wait")["content"]),
    }
    target_wire, retry_wire = (
        json.dumps(case.request(call)["messages"], ensure_ascii=False) for call in target_calls[:2]
    )
    assert "c3-question" in target_wire and "<session_message" in target_wire
    assert "这是第 1 次通信恢复" not in target_wire
    assert "这是第 1 次通信恢复" in retry_wire
    for wire in (target_wire, retry_wire):
        assert f"target_thread_uri={reply_target_uri}" in wire
        assert "kind=reply" in wire
        assert "delivery=queue" in wire
        assert f"reply_to_communication_id={question_receipt['communication_id']}" in wire
    assert results["wait"]["status"] == "completed", results
    source_node = await source.session_node(source_session)
    target_node = await target.session_node(target_session)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as source_store, closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as target_store:
        question = target_store.get_communication_inbox(results["question"]["communication_id"])
        answer = source_store.get_communication_inbox(results["reply"]["communication_id"])
        assert (question.source_gateway_id, question.source_workspace_id, question.source_session_id) == (source.gateway_id, source.workspace_id, source_session)
        assert question.target_gateway_id == target.gateway_id and question.target_workspace_id == target.workspace_id
        assert (answer.source_gateway_id, answer.source_workspace_id, answer.source_session_id) == (target.gateway_id, target.workspace_id, target_session)
        assert answer.reply_to_communication_id == question.communication_id
        assert answer.state == question.state == "target_accepted"
        assert answer.job_id is question.job_id is None
        # 执行归属只由目标 Thread 队列给出。联邦链路仍使用各自原目标身份。
        async def actual_job(communication_receipt, owner):
            async with asyncio.timeout(20):
                while True:
                    observed = (await owner.client.post("/api/gateway/federation/relay", json={
                        "operation": "thread_activity", "target": communication_receipt["target"],
                        "body": {"source": communication_receipt["source"], "target": communication_receipt["target"],
                                 "communication_id": communication_receipt["communication_id"]},
                    })).raise_for_status().json()["data"]
                    if observed["job_id"] is not None:
                        return await _completed(owner.client, observed["job_id"])
                    await asyncio.sleep(.05)

        reply_job = await actual_job(results["reply"], source)
        target_job = await actual_job(results["question"], target)
        channels = {name: node.channels() for name, node in nodes.items()}
        assert source.channels() == [(nodes["a"].gateway_id, "inbound")]
        assert target.channels() == [(nodes["a"].gateway_id, "inbound")]
        (artifacts / "c3-actual.json").write_text(json.dumps({
            "question": asdict(question), "reply": asdict(answer), "tools": results, "channels": channels,
            "source_job": source_job, "target_job": target_job, "reply_job": reply_job,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    hub_catalog = await nodes["a"].client.get("/api/v1/session-catalog/export")
    assert hub_catalog.status_code == 200 and hub_catalog.json()["data"]["items"] == []


@pytest.mark.parametrize("communication_triad", [{
    "gateway_asgi_apps": {"c": "tests.support.communication.legacy_gateway_app:app"},
}], indirect=True)
@pytest.mark.asyncio
async def test_old_federation_handshake_refuses_precise_thread_delivery(communication_triad) -> None:
    case = communication_triad
    sender, receiver = case.nodes["b"], case.nodes["c"]
    source_session = await create_session(sender.client, "旧握手验收来源")
    target_session = await create_session(receiver.client, "旧握手验收目标")

    async def address(node, session_id: str) -> dict[str, str]:
        response = await node.client.get(f"/api/v1/sessions/{session_id}/main-thread")
        return {"gateway_id": node.gateway_id, "workspace_id": node.workspace_id, "session_id": session_id,
                "thread_id": response.raise_for_status().json()["data"]["thread_id"]}

    source, target = await address(sender, source_session), await address(receiver, target_session)
    rejected_id = "comm_" + "9" * 32
    refusals = {}
    for operation in ("send", "thread_activity", "thread_start_or_steer_turn"):
        body = {"source": source, "target": target}
        if operation != "thread_activity":
            body.update(communication_id=rejected_id, request_id="legacy-send-proof",
                        payload={"kind": "result", "content": "不应交给 Backend"})
        if operation == "thread_start_or_steer_turn":
            body["start_or_steer_turn"] = True
        refused = await sender.client.post("/api/gateway/federation/relay", json={
            "operation": operation, "target": target, "body": body,
        })
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == FEDERATION_CAPABILITY_DENIED, refused.text
        assert refused.json()["detail"]["detail"].get("delivery") is None, refused.text
        refusals[operation] = refused.json()
    node = await receiver.session_node(target_session)
    with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store, pytest.raises(KeyError):
        store.get_communication_inbox(rejected_id)
    (case.artifacts / "legacy-federation-capabilities.json").write_text(json.dumps({
        "refusals": refusals,
        "channels": {key: value.channels() for key, value in case.nodes.items()},
    }, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_triad", [{"alternate_target": "c"}], indirect=True)
async def test_steering_reconciles_on_second_explicit_connection(communication_triad) -> None:
    case = communication_triad
    sender, receiver = case.nodes["a"], case.nodes["c"]
    source_session = await create_session(sender.client, "双连接来源")
    target_session = await create_session(receiver.client, "双连接目标")

    async def address(node, session):
        main = (await node.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]
        return {"gateway_id": node.gateway_id, "workspace_id": node.workspace_id,
                "session_id": session, "thread_id": main["thread_id"]}

    source, target = await address(sender, source_session), await address(receiver, target_session)
    await _set_remote_policy(receiver, sender, "permit-two-routes", "send", "thread_activity", "thread_start_or_steer_turn")
    call, = await case.plan(receiver, target_session, [{"content": "相同原操作只派发一次"}])
    control = case.replay.control
    communication_id = "comm_" + "3" * 32
    phase = "communication.target.accepted"
    base = {"source": source, "target": target, "communication_id": communication_id}
    steering = {**base, "request_id": "same-steering-operation", "start_or_steer_turn": True,
                "payload": {"content": "双连接恢复引导原文", "kind": "result"}}

    async def relay(operation, body, request_id, connection_id=None):
        headers = {"X-Request-ID": request_id}
        if connection_id is not None:
            headers["X-Backyard-Gateway-Connection-Id"] = connection_id
        response = await sender.client.post("/api/gateway/federation/relay", headers=headers,
            json={"operation": operation, "target": target, "body": body})
        assert response.headers["X-Request-ID"] == request_id
        return response

    ambiguous = await relay("thread_start_or_steer_turn", steering, "explicit-route-required")
    assert ambiguous.status_code == 409 and ambiguous.json()["detail"]["code"] == FEDERATION_TARGET_AMBIGUOUS
    control.arm(communication_id, phase)
    pending = asyncio.create_task(relay("thread_start_or_steer_turn", steering, "lost-first-response", "rgw_c3_c"))
    try:
        await asyncio.to_thread(control.acknowledged, communication_id, phase, 20)
        node = await receiver.session_node(target_session)
        with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            original = store.get_communication_inbox(communication_id)
        assert original.target_thread_id == target["thread_id"]
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        control.release(communication_id, phase)
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    second = await relay("thread_start_or_steer_turn", steering, "reconcile-second-route", "rgw_c3_alternate_c")
    accepted = second.raise_for_status().json()["data"]
    assert accepted["admission_id"] == original.admission_id and accepted["target"] == target
    async with asyncio.timeout(25):
        while True:
            observed = (await relay("thread_activity", base, "observe-second-route", "rgw_c3_alternate_c"))
            state = observed.raise_for_status().json()["data"]
            if state.get("disposition") == "opened":
                break
            await asyncio.sleep(.05)
    await _completed(receiver.client, state["job_id"])
    assert json.dumps(case.request(call)["messages"], ensure_ascii=False).count("双连接恢复引导原文") == 1
    (case.artifacts / "steering-second-connection.json").write_text(json.dumps({
        "ambiguous": ambiguous.json(), "original": asdict(original), "reconciled": accepted, "observed": state,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


async def _set_remote_policy(receiver, sender, revision: str, *capabilities: str) -> None:
    path = "/api/gateway/config/sources/gateway_mutable_override"
    status = "/api/gateway/config/reload-status"
    before = (await receiver.client.get(status)).raise_for_status().json()["data"]["revision"]
    initial = (await receiver.client.get(path)).raise_for_status().json()["data"]
    document = commentjson.loads(initial["jsonc"])
    permissions = document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {})
    permissions["federation"] = {"default_effect": "deny", "rules": [
        {"capability": capability, "effect": "allow", "principal_ref": principal_ref_for_gateway(sender.gateway_id)}
        for capability in capabilities
    ]}
    edited = await receiver.client.put(path, json={
        "gateway_id": receiver.gateway_id, "source_key": "gateway_mutable_override",
        "jsonc": json.dumps(document, ensure_ascii=False),
        "base_file_digest": initial["file_digest"], "base_layer_revision": initial["layer_revision"],
        "base_layer_digest": initial["layer_digest"], "expected_active_revision": initial["active_revision"],
        "expected_active_digest": initial["active_digest"], "idempotency_key": revision,
    })
    assert edited.status_code == 200 and edited.json()["data"]["edit"]["state"] == "active", edited.text
    async with asyncio.timeout(10):
        while True:
            current = (await receiver.client.get(status)).raise_for_status().json()["data"]
            if current["healthy"] and current["revision"] != before:
                return
            await asyncio.sleep(.05)


@pytest.mark.asyncio
async def test_remote_collaboration_rechecks_native_policy_after_acceptance(communication_triad) -> None:
    case = communication_triad
    sender, receiver = case.nodes["b"], case.nodes["c"]
    source_session = await create_session(sender.client, "跨 Gateway 来源")
    target_session = await create_session(receiver.client, "跨 Gateway 目标")

    async def address(node, session: str) -> dict[str, str]:
        response = await node.client.get(f"/api/v1/sessions/{session}/main-thread")
        assert response.status_code == 200, response.text
        return {"gateway_id": node.gateway_id, "workspace_id": node.workspace_id,
                "session_id": session, "thread_id": response.json()["data"]["thread_id"]}

    source, target = await address(sender, source_session), await address(receiver, target_session)
    child = "thr_" + case.replay.control.next_uuid("thr")
    await case.plan(receiver, target_session, [{"content": "子 Thread 初始化完成"}], thread_id=child)
    await case.plan(receiver, target_session, [
        _tool("task", {"description": "初始化跨端协作目标。", "subagent_type": "general-purpose"}, "create-remote-target"),
        {"content": "已委派目标 Thread"}, {"content": "已处理委派回报"},
    ])
    creation = await receiver.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "创建协作目标"}, "run": {},
    }))
    await _completed(receiver.client, creation.raise_for_status().json()["data"]["job_id"])
    async with asyncio.timeout(30):
        while True:
            children = (await receiver.client.get(f"/api/v1/sessions/{target_session}/child-threads")).raise_for_status()
            if any(item["thread_id"] == child and item["report_status"] in {"completed", "completed_empty"}
                   for item in children.json()["data"]["items"]):
                break
            await asyncio.sleep(.05)
    main_target = target
    target = {**main_target, "thread_id": child}
    timings = []

    async def policy(revision: str, *capabilities: str) -> None:
        await _set_remote_policy(receiver, sender, revision, *capabilities)

    async def relay(operation: str, **fields: object):
        started = perf_counter()
        response = await sender.client.post("/api/gateway/federation/relay", json={
            "operation": operation, "target": target, "body": {"source": source, "target": target, **fields},
        })
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        timings.append({"operation": operation, "status": response.status_code,
                        "ms": (perf_counter() - started) * 1000,
                        "request_id": response.headers["X-Request-ID"], "bytes": len(response.content)})
        return response

    running_call, accepted_call = await case.plan(receiver, target_session, [
        {"content": "等待远端协作"}, {"content": "远端定向交付"},
    ], thread_id=child)
    control = case.replay.control
    control.arm(running_call, "model.response_ready")
    try:
        running = await receiver.client.post(f"/api/v1/sessions/{target_session}/threads/{child}/messages", json=with_message_run_operation_id({
            "message": {"content": "初始化目标执行"}, "run": {"agent_id": "default"},
        }))
        assert running.status_code == 200, running.text
        await asyncio.to_thread(control.acknowledged, running_call, "model.response_ready", 40)
        await policy("ordinary-and-activity", "send", "thread_activity")
        first = await relay("thread_activity")
        assert first.status_code == 200, first.text
        activity = first.json()["data"]
        assert activity["target"] == target
        assert not activity["can_start_or_steer_turn"]
        ordinary = "comm_" + "6" * 32
        ordinary_result = await relay("send", communication_id=ordinary, request_id="remote-ordinary",
                                      payload={"content": "普通发送获准", "kind": "result"})
        assert ordinary_result.status_code == 200 and ordinary_result.json()["data"]["target"] == target, ordinary_result.text
        root = f"/api/v1/sessions/{target_session}"
        async with asyncio.timeout(10):
            while True:
                pending = (await receiver.client.get(f"{root}/pending-requests", params={"thread_id": child})).raise_for_status().json()["data"]
                if row := next((item for item in pending["requests"] if item["operation_id"] == ordinary_result.json()["data"]["admission_id"]), None):
                    break
                await asyncio.sleep(.05)
        assert not row["steerable"] and not row["editable"]
        conversion = await receiver.client.post(f"{root}/threads/{child}/pending-requests/{row['message_id']}/steer", json={
            "operation_id": "remote-without-steer-scope", "expected_thread_revision": pending["thread_revision"],
        })
        assert conversion.status_code == 409 and "原协作来源当前无权引导" in conversion.text, conversion.text
        original = (await relay("thread_activity", communication_id=ordinary)).raise_for_status().json()["data"]
        assert (original["delivery"], original["disposition"]) == ("queue", "queued")
        steer_id = "comm_" + "a" * 32
        steer_refusal = await relay(
            "thread_start_or_steer_turn", communication_id=steer_id, request_id="remote-auto-steer-denied",
            payload={"content": "普通发送权限不授予 Steer", "kind": "result"},
            start_or_steer_turn=True,
        )
        assert steer_refusal.status_code == 403, steer_refusal.text
        reply = "comm_" + "7" * 32
        reply_refusal = await relay("reply", communication_id=reply, request_id="remote-reply-denied",
                                    payload={"content": "不同授权的回复", "kind": "reply", "reply_to_communication_id": ordinary})
        assert reply_refusal.status_code == 403, reply_refusal.text
        # 不设独立 withdraw 策略；按普通 send 权限撤回。
        withdrawal = await relay("thread_withdraw", communication_id=ordinary)
        assert withdrawal.status_code == 200 and withdrawal.json()["data"]["outcome"] == "withdrawn", withdrawal.text
        steering = "comm_" + "8" * 32
        action = {"communication_id": steering, "request_id": "remote-steering-proof",
                  "payload": {"content": "允许后，恢复只能派发一次", "kind": "result"},
                  "start_or_steer_turn": True}
        denied = await relay("thread_start_or_steer_turn", **action)
        assert denied.status_code == 403 and denied.json()["detail"]["detail"].get("delivery") is None, denied.text
        node = await receiver.session_node(target_session)
        with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            for identity in (steering, steer_id):
                with pytest.raises(KeyError):
                    store.get_communication_inbox(identity)
        await policy("permit-original-steering", "send", "thread_activity", "thread_start_or_steer_turn")
        phase = "communication.target.accepted"
        control.arm(steering, phase)
        pending = asyncio.create_task(relay("thread_start_or_steer_turn", **action))
        try:
            await asyncio.to_thread(control.acknowledged, steering, phase, 10)
            async with asyncio.timeout(10):
                while True:
                    committed = await relay("thread_activity", communication_id=steering)
                    assert committed.status_code == 200, committed.text
                    if committed.json()["data"].get("disposition") == "pending_steering":
                        break
                    await asyncio.sleep(.05)
            await policy("revoke-original-steering", "send", "thread_activity")
        finally:
            control.release(steering, phase)
            refused = await pending
        assert refused.status_code == 403 and refused.json()["detail"]["detail"]["delivery"] == "unconfirmed", refused.text
        await policy("restore-original-steering", "send", "thread_activity", "thread_start_or_steer_turn")
        reconciled = await relay("thread_start_or_steer_turn", **action)
        assert reconciled.status_code == 200, reconciled.text
        with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            original = store.get_communication_inbox(steering)
        assert original.job_id is None
        control.release(running_call, "model.response_ready")
        await _completed(receiver.client, running.json()["data"]["job_id"])
        async with asyncio.timeout(15):
            while True:
                delivered = (await relay("thread_activity", communication_id=steering)).raise_for_status().json()["data"]
                if delivered.get("disposition") == "opened":
                    break
                await asyncio.sleep(.05)
        assert reconciled.json()["data"]["admission_id"] == original.admission_id
        assert original.source_gateway_id == sender.gateway_id and original.source_thread_id == source["thread_id"]
        assert original.target_thread_id == child != main_target["thread_id"]
        assert (await _completed(receiver.client, delivered["job_id"]))["thread_id"] == child
        assert "允许后，恢复只能派发一次" in json.dumps(case.request(accepted_call)["messages"], ensure_ascii=False)
        (case.artifacts / "remote-collaboration-policy.json").write_text(json.dumps({
            "denied": denied.json(), "refused_conversion": conversion.json(),
            "revoked_after_acceptance": refused.json(), "reconciled": reconciled.json(),
            "receipt": asdict(original), "delivery": delivered, "channels": {key: value.channels() for key, value in case.nodes.items()},
            "timings": timings,
        }, ensure_ascii=False, indent=2))
    finally:
        control.release(running_call, "model.response_ready")
