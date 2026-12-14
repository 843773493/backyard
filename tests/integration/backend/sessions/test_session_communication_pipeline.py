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

import commentjson
import pytest

from app.core.key_lock_pool import KEY_LOCK_SHARDS
from app.core.resource_uri import thread_resource_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.gateway.federation.ports import principal_ref_for_gateway
from app.protocol.federation import FEDERATION_CAPABILITY_DENIED
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
)
from configs.maintenance.startup import prepare_startup_migrations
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
from tests.support.e2e_control.harness import control_request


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
                                   headers={"X-BoxTeam-Communication-Origin": case.gateway_id},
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
    configuration = _configuration(uri, "context_and_run")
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


@pytest.mark.asyncio
async def test_interrupt_then_send_and_withdraw_share_real_thread_queue(communication_case: CommunicationCase) -> None:
    case = communication_case
    source = await create_session(case.client, "定向发送来源")
    target = await create_session(case.client, "定向发送目标")
    source_thread = (await case.client.get(f"/api/v1/sessions/{source}/main-thread")).json()["data"]["thread_id"]
    target_thread = (await case.client.get(f"/api/v1/sessions/{target}/main-thread")).json()["data"]["thread_id"]
    source_address = {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                      "session_id": source, "thread_id": source_thread}
    target_address = {**source_address, "session_id": target, "thread_id": target_thread}
    first_call, user_call, directed_call = await case.plan(target, [
        {"content": "保持原执行活动"}, {"content": "先处理原队首"}, {"content": "再处理协作输入"},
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
        assert activity["steer_blocker"] == "user_input_pending"
        assert activity["can_interrupt_then_send"] and not activity["can_steer"]
        doomed = "comm_" + "a" * 32
        acceptance = {"request_id": "withdraw-probe", "communication_id": doomed,
                      "payload": {"content": "不应进入模型", "kind": "result"}}
        await relay("send", **acceptance)
        withdrawn = await relay("thread_withdraw", communication_id=doomed)
        assert withdrawn["outcome"] == "withdrawn", withdrawn
        assert (await relay("thread_activity", communication_id=doomed))["terminal_outcome"] == "withdrawn"
        batch_member, late_message = ("comm_" + char * 32 for char in ("d", "e"))
        # 两种 ID 命中同一分片时，批次锁仍不能等自己释放。
        shard = zlib.crc32(batch_member.encode()) % KEY_LOCK_SHARDS
        batch_id = next(f"cop_{index:064x}" for index in range(1024)
                        if zlib.crc32(f"cop_{index:064x}".encode()) % KEY_LOCK_SHARDS == shard)
        await relay("send", **{**acceptance, "communication_id": batch_member})
        # 用真实申请的持久队列项，而不是只覆盖尚未绑定的 inbox。
        async with asyncio.timeout(10):
            while (await relay("thread_activity", communication_id=batch_member))["job_id"] is None:
                await asyncio.sleep(.05)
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
        directed = "comm_" + "b" * 32
        params = {"request_id": "directed-probe", "communication_id": directed,
                  "payload": {"content": "打断后的独立协作输入", "kind": "result"},
                  "directed": {"mode": "interrupt_then_send", "execution_id": execution, "source_execution_id": "source-probe"}}
        receipt = await relay("thread_interrupt_then_send", **params)
        assert receipt == await relay("thread_interrupt_then_send", **params)
        settled = await wait_for_opened_message(case.client, user)
        await _completed(case.client, settled["job_id"])
        async with asyncio.timeout(20):
            while True:
                delivered = await relay("thread_activity", communication_id=directed)
                if delivered["job_id"] is not None:
                    break
                assert delivered["terminal_outcome"] is None, delivered
                await asyncio.sleep(.05)
        await _completed(case.client, delivered["job_id"])
        assert "这一条已经在队列" in json.dumps(case.request(user_call), ensure_ascii=False)
        request_text = json.dumps(case.request(directed_call), ensure_ascii=False)
        assert "打断后的独立协作输入" in request_text and "不应进入模型" not in request_text
        with sqlite3.connect(case.main_thread_node(target) / "rollout/index.sqlite") as db:
            assert db.execute("SELECT outcome FROM executions WHERE job_id=?", (first["job_id"],)).fetchone() == ("cancelled",)
            assert db.execute("SELECT job_id FROM execution_queue WHERE dispatch_order IS NOT NULL ORDER BY dispatch_order").fetchall() == [
                (first["job_id"],), (settled["job_id"],), (delivered["job_id"],),
            ]
        case.record("interrupt-send-and-withdraw", {"receipt": receipt, "withdrawn": withdrawn,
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
    tool_call, = await case.plan(target_session, [
        _tool("read_file", {"path": "README.md"}, "hold-batch"),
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

    dropped, retained = ("comm_" + char * 32 for char in ("4", "5"))
    before_seal = "unsealed-steer-candidate"
    seal_phase = "context.control.before_admission"
    armed = False
    next_call = None
    control_address = json.loads(control.environment["BOXTEAM_E2E_TEST_CONTROL"])
    try:
        response = await case.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
            "message": {"content": "先完成完整工具批次"}, "run": {"agent_id": "default"},
        }))
        job_id = response.raise_for_status().json()["data"]["job_id"]
        await asyncio.to_thread(control.acknowledged, holding, phase, 25)
        activity = await relay("thread_activity")
        assert activity["can_steer"] and activity["execution"]["job_id"] == job_id
        execution = activity["execution"]["execution_id"]
        accepted = {}
        for identity, content in ((dropped, "withdrawn-before-seal"), (retained, "retained-until-seal")):
            accepted[identity] = await relay(
                "thread_steer", communication_id=identity, request_id=identity,
                payload={"content": content, "kind": "result"},
                directed={"mode": "steer", "execution_id": execution, "source_execution_id": "steer-proof"},
            )
            async with asyncio.timeout(10):
                while not (state := await relay("thread_activity", communication_id=identity)).get("steer_state"):
                    await asyncio.sleep(.05)
            assert state["steer_state"] == "pending"
        # Graph 已把队首 Steer 选入本次请求并为它计算计划身份，尚未取得封存独占准入。
        control.arm_match(before_seal, seal_phase, {
            "session_id": target_session, "thread_id": target["thread_id"], "kind": "tool_set",
        })
        armed = True
        control.release(holding, phase)
        old_plan = await asyncio.to_thread(control.acknowledged_match, before_seal)
        steer_suffix = ":steer:" + sha256_jcs({"operation_id": accepted[dropped]["admission_id"]})
        assert old_plan["details"]["recovery_ref"].endswith(steer_suffix)
        assert (await relay("thread_withdraw", communication_id=dropped))["outcome"] == "withdrawn"
        receipt = await relay("thread_activity", communication_id=dropped)
        assert receipt["steer_state"] == "not_applied" and receipt["steer_reason"] == "withdrawn"
        # 不为已分配回调 ID 的旧候选提供 Provider 响应；只有重准备后的真实 ID 可调用。
        next_call, = await case.plan(target_session, [{"content": "采用仍然有效的补充"}])
        control.arm(next_call, "model.response_ready")
        control_request(control_address, {"action": "release_match", "barrier_id": before_seal})
        await asyncio.to_thread(control.acknowledged, next_call, "model.response_ready", 25)
        retained_receipt = await relay("thread_activity", communication_id=retained)
        assert retained_receipt["steer_state"] == "applied" and retained_receipt["job_id"] == job_id
        assert (await relay("thread_withdraw", communication_id=retained))["outcome"] == "already_started"
        wire = case.request(next_call)["messages"]
        assert "withdrawn-before-seal" not in json.dumps(wire)
        assert "retained-until-seal" in json.dumps(wire)
        assert sum(message["role"] == "tool" and message["tool_call_id"] == "hold-batch" for message in wire) == 1
        case.record("steer-withdrawal", {
            "unsealed": old_plan, "withdrawn": receipt, "sealed": retained_receipt, "wire": wire,
        })
    finally:
        if armed:
            control_request(control_address, {"action": "release_match", "barrier_id": before_seal})
        control.release(holding, phase)
        if next_call is not None:
            control.release(next_call, "model.response_ready")
    await _completed(case.client, job_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_case", [{"barrier": True}, {"barrier": "after_job"}],
                         indirect=True, ids=["no-job", "queue-accepted-before-inbox"])
async def test_withdraw_before_inbox_binding_keeps_original_wait_and_restart(communication_case: CommunicationCase) -> None:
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
        _tool("wait_for_session", {"target_session_id": target_session, "communication_id": communication_id,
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
        active = await submit(target_session, "先占用目标执行")
        await asyncio.to_thread(control.acknowledged, running, phase, 20)
        acceptance = {"request_id": "withdraw-before-inbox", "payload": {"content": "禁止出现在模型请求", "kind": "result"}}
        original = await relay("send", **acceptance)
        marker = case.artifacts / ("barrier-after_job.json" if case.barrier_stage == "after_job" else "before-source.json")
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
        result = await relay("thread_withdraw")
        assert result["outcome"] == "withdrawn", result
        await _completed(case.client, waiting)
        wait, = [json.loads(message["content"]) for message in case.request(done_call)["messages"] if message["role"] == "tool"]
        assert wait["status"] == "cancelled" and wait["observed"][0]["state"] == "cancelled", wait
        control.release(running, phase)
        await _completed(case.client, active)
        await case.hard_restart()
        assert await relay("send", **acceptance) == original
        assert (await relay("thread_activity"))["terminal_outcome"] == "withdrawn"
        with closing(sqlite3.connect(case.main_thread_node(target_session) / "rollout/index.sqlite")) as db:
            rows = db.execute(
                "SELECT q.phase,e.outcome FROM runtime_execution_wakeups w "
                "JOIN execution_queue q USING(job_id) JOIN executions e ON e.execution_id=q.execution_id WHERE w.source_id=?",
                (communication_id,),
            ).fetchall()
        assert rows == ([("terminal", "cancelled")] if case.barrier_stage == "after_job" else [])
        case.record("withdraw-while-waiting", {"acceptance": original, "wait": wait, "queue": rows})
    finally:
        control.release(running, phase)


@pytest.mark.asyncio
async def test_restart_after_original_interrupt_commit_before_inbox_binding(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_session = await create_session(case.client, "打断恢复来源")
    target_session = await create_session(case.client, "打断恢复目标")

    async def address(session_id: str) -> dict[str, str]:
        response = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
        assert response.status_code == 200, response.text
        return {"gateway_id": case.gateway_id, "workspace_id": case.backend.workspace_id,
                "session_id": session_id, "thread_id": response.json()["data"]["thread_id"]}

    source, target = await address(source_session), await address(target_session)
    original_call, recovered_call = await case.plan(target_session, [
        {"content": "原执行不能恢复"}, {"content": "恢复后处理协作消息"},
    ])
    control = case.replay.control
    control.arm(original_call, "model.response_ready")
    phase = "communication.interrupt.accepted"
    communication_id = "comm_" + "1" * 32
    control.arm_match("committed-interrupt", phase, {"communication_id": communication_id})
    try:
        running = await case.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
            "message": {"content": "等待打断"}, "run": {"agent_id": "default"},
        }))
        assert running.status_code == 200, running.text
        await asyncio.to_thread(control.acknowledged, original_call, "model.response_ready", 30)
        activity = await case.client.post("/api/gateway/federation/relay", json={
            "operation": "thread_activity", "target": target, "body": {"source": source, "target": target},
        })
        assert activity.status_code == 200, activity.text
        original_execution = activity.json()["data"]["execution"]["execution_id"]
        request = {"operation": "thread_interrupt_then_send", "target": target, "body": {
            "source": source, "target": target, "communication_id": communication_id, "request_id": "crash-after-interrupt",
            "payload": {"content": "必须只交付一次", "kind": "result"},
            "directed": {"mode": "interrupt_then_send", "execution_id": original_execution, "source_execution_id": "source-crash-probe"},
        }}
        accepted = await case.client.post("/api/gateway/federation/relay", json=request)
        assert accepted.status_code == 200, accepted.text
        command_id = "intr_" + hashlib.sha256(accepted.json()["data"]["admission_id"].encode()).hexdigest()[:32]
        matched = await asyncio.to_thread(control.acknowledged_match, "committed-interrupt")
        assert matched["operation_id"] == command_id
        target_node = await case.session_node(target_session)
        with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
            pending = store.get_communication_inbox(communication_id)
        assert pending.state == "target_accepted" and pending.job_id is None
        await case.hard_restart()
        replayed = await case.client.post("/api/gateway/federation/relay", json=request)
        assert replayed.status_code == 200 and replayed.json()["data"] == accepted.json()["data"]
        async with asyncio.timeout(25):
            while True:
                with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME, read_only=True)) as store:
                    recovered = store.get_communication_inbox(communication_id)
                if recovered.state == "execution_bound":
                    break
                assert recovered.state == "target_accepted", recovered
                await asyncio.sleep(.05)
        await _completed(case.client, recovered.job_id)
        response = await case.client.post("/api/gateway/federation/relay", json={
            "operation": "thread_activity", "target": target,
            "body": {"source": source, "target": target, "communication_id": communication_id},
        })
        assert response.status_code == 200, response.text
        receipt = response.json()["data"]
        assert receipt["interrupt_request_id"] == command_id and receipt["interrupt_state"] == "boundary_satisfied"
        assert "必须只交付一次" in json.dumps(case.request(recovered_call)["messages"], ensure_ascii=False)
        with sqlite3.connect(case.main_thread_node(target_session) / "rollout/index.sqlite") as db:
            assert db.execute("SELECT outcome FROM executions WHERE execution_id=?", (original_execution,)).fetchone() == ("cancelled",)
            assert db.execute("SELECT job_id FROM runtime_execution_wakeups WHERE source_id=?", (communication_id,)).fetchall() == [(recovered.job_id,)]
        case.record("interrupt-commit-crash", {"before": asdict(pending), "after": receipt})
    finally:
        control_request(json.loads(control.environment["BOXTEAM_E2E_TEST_CONTROL"]), {"action": "release_match", "barrier_id": "committed-interrupt"})
        control.release(original_call, "model.response_ready")


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_case", [{"trace": True}], indirect=True)
async def test_c1_real_send_worker_wait_read(communication_case: CommunicationCase) -> None:
    case = communication_case
    source_session = await create_session(case.client, "C1 source")
    target_session = await create_session(case.client, "C1 target")
    source_main = (await case.client.get(f"/api/v1/sessions/{source_session}/main-thread")).json()["data"]["thread_id"]
    target_main = (await case.client.get(f"/api/v1/sessions/{target_session}/main-thread")).json()["data"]["thread_id"]
    await case.plan(target_session, [{"content": "c1-target-result"}])
    first_call, = await case.plan(source_session, [_tool("send_message_to_session", {
        "target_session_id": target_session, "content": "c1-private-message", "kind": "result",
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
            _tool("wait_for_session", {"target_session_id": target_session,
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
    results = {"receipt": tools["send_message_to_session"], "wait": tools["wait_for_session"], "read": tools["invoke_extension_tool"]}
    assert results["receipt"] == receipt
    case.record("c1-tool-results", results)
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
        assert inbox.target_thread_id == target_main and inbox.state == "execution_bound"
        assert source_store.list_pending_communication_outboxes() == ()
        assert target_store.list_target_accepted_communication_inboxes() == ()
        target_job = await _completed(case.client, inbox.job_id)
        case.record("c1-binding", {"inbox": asdict(inbox), "source_job": source_job, "target_job": target_job})
    database = case.main_thread_node(target_session) / "rollout/index.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT execution_origin,turn_id FROM executions").fetchall() == [("turn", inbox.turn_id)]
        assert connection.execute("SELECT turn_id FROM turn_records").fetchall() == [(inbox.turn_id,)]
        assert connection.execute("SELECT source_id,job_id FROM runtime_execution_wakeups").fetchall() == [(receipt["communication_id"], inbox.job_id)]


@pytest.mark.asyncio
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
    await case.plan(source, [{"content": "child 初始化完成。"}], thread_id=child)
    await case.plan(source, [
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
    await case.plan(target, [{"content": "目标 main 完成 child 发送的任务。"}])
    send_provider_id = "child-source-send"
    first_call, = await case.plan(source, [_tool("send_message_to_session", {
        "target_session_id": target, "content": "来自真实 child 的唯一通信。", "kind": "result",
    }, send_provider_id)], thread_id=child)
    send_call = first_call + ":tool-call:" + send_provider_id
    case.replay.control.arm(send_call, "test.tool_result.committed")
    response = await case.client.post(f"/api/v1/sessions/{source}/threads/{child}/messages", json=with_message_run_operation_id({
        "message": {"content": "向目标发送结果，并通过原 communication 等待完成。"}, "run": {},
    }))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["thread_id"] == response.json()["data"]["dispatch"]["thread_id"] == child
    try:
        await asyncio.to_thread(case.replay.control.acknowledged, send_call, "test.tool_result.committed", 30)
        sent = case.tool_result(source, send_call)
        receipt = json.loads(sent["content"])
        following = await case.plan(source, [
            _tool("wait_for_session", {"target_session_id": target,
                  "communication_id": receipt["communication_id"], "timeout_seconds": 60}, "child-source-wait"),
            {"content": "child 已确认目标完成。"},
        ], thread_id=child)
    finally:
        case.replay.control.release(send_call, "test.tool_result.committed")
    source_job = await _completed(case.client, response.json()["data"]["job_id"])
    assert (source_job["session_id"], source_job["thread_id"]) == (source, child)
    final_request = case.request(following[-1])
    tools = {row["name"]: json.loads(row["content"]) for row in final_request["messages"] if row["role"] == "tool"}
    assert tools["send_message_to_session"] == receipt
    assert tools["wait_for_session"]["status"] == "completed"

    def operation(kind: str, model_call: str, provider_call: str) -> str:
        preimage = json.dumps([kind, source, child, model_call, provider_call], separators=(",", ":"))
        return "cop_" + hashlib.sha256(preimage.encode()).hexdigest()

    send_operation = operation("send", first_call, send_provider_id)
    wait_operation = operation("wait", following[0], "child-source-wait")
    source_node = await case.session_node(source)
    target_node = await case.session_node(target)
    with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as source_store, closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as target_store:
        outbox = source_store.get_communication_outbox(send_operation)
        inbox = target_store.get_communication_inbox(receipt["communication_id"])
        assert outbox.source_thread_id == inbox.source_thread_id == child
        assert outbox.target_thread_id == inbox.target_thread_id == target_main
        assert outbox.session_id == inbox.source_session_id == source
        assert outbox.communication_id == receipt["communication_id"]
        assert inbox.state == "execution_bound" and inbox.turn_id == f"turn-{inbox.execution_id}"
        assert outbox.target_session_id == inbox.session_id == target
        target_job = await _completed(case.client, inbox.job_id)
        assert target_job["thread_id"] == target_main
        case.record("child-source-ledger", {"outbox": asdict(outbox), "inbox": asdict(inbox), "receipt": receipt})
    with sqlite3.connect((source_node / CONTROL_DATABASE_NAME).as_uri() + "?mode=ro", uri=True) as connection:
        observations = [json.loads(row[0]) for row in connection.execute(
            "SELECT request_json FROM remote_observations WHERE side='source'",
        )]
        wait, = [row for row in observations if row["envelope"]["source_call_id"] == wait_operation]
        assert wait["envelope"]["source"]["thread_id"] == child
        assert wait["envelope"]["source"]["session_id"] == source
        assert wait["envelope"]["target"]["thread_id"] == target_main
        assert connection.execute("SELECT COUNT(*) FROM communication_outbox WHERE source_thread_id=?", (child,)).fetchone() == (1,)
    committed = [event["details"] for event in case.replay.control.events
                 if event["phase"] == "test.tool_result.committed" and event["operation_id"] in {
                     send_call, following[0] + ":tool-call:child-source-wait",
                 }]
    assert len(committed) == 2 and {(row["session_id"], row["thread_id"]) for row in committed} == {(source, child)}
    case.record("child-source-owner", {"source_main": source_main, "child": child, "target_main": target_main,
                                      "send_operation": send_operation, "wait_operation": wait_operation,
                                      "wait": wait, "committed": committed, "source_job": source_job})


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
        _tool("send_message_to_session", {"target_session_id": target_session, "content": "c2-private-message"}, "call_c2_send"),
        {"content": "c2-source-accepted"},
    ])
    await case.plan(target_session, [{"content": "c2-target-recovered"}])
    response = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "c2-source-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    await _completed(case.client, response.json()["data"]["job_id"])
    receipt, = [json.loads(message["content"]) for message in case.request(source_calls[-1])["messages"] if message["role"] == "tool" and message["name"] == "send_message_to_session"]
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
    # 启动 owner 必须自己绑定；此断言之前没有任何 read/wait 请求。
    with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as store:
        inbox = store.get_communication_inbox(barrier["communication_id"])
        assert inbox.state == "execution_bound" and inbox.admission_id == barrier["admission_id"]
        assert inbox.admission_claim_generation > claimed.admission_claim_generation
    target_job = await _completed(case.client, inbox.job_id)
    resumed_calls = await case.plan(source_session, [
        _tool("wait_for_session", {"target_session_id": target_session, "communication_id": receipt["communication_id"], "timeout_seconds": 20}, "call_c2_wait"),
        {"content": "c2-observation-completed"},
    ])
    resumed = await case.client.post(f"/api/v1/sessions/{source_session}/messages", json=with_message_run_operation_id({
        "message": {"content": "c2-resume-trigger"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert resumed.status_code == 200, resumed.text
    await _completed(case.client, resumed.json()["data"]["job_id"])
    results["wait"], = [json.loads(message["content"]) for message in case.request(resumed_calls[-1])["messages"] if message["role"] == "tool" and message["name"] == "wait_for_session"]
    assert results["wait"]["status"] == "completed", results
    with sqlite3.connect(before.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT execution_id,execution_origin,turn_id FROM executions").fetchall() == [(inbox.execution_id, "turn", inbox.turn_id)]
        assert connection.execute("SELECT turn_id FROM turn_records").fetchall() == [(inbox.turn_id,)]
        assert connection.execute("SELECT source_id,job_id FROM runtime_execution_wakeups").fetchall() == [(barrier["communication_id"], inbox.job_id)]
    case.record("c2-recovery", {"before": asdict(claimed), "after": asdict(inbox), "target_job": target_job, "tools": results})


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_case", [
    {"barrier": "after_outbox"}, {"barrier": "after_receipt"},
    {"barrier": "after_wakeup"}, {"barrier": "after_job", "trace": True},
], indirect=True, ids=["source-outbox", "target-acceptance-before-source-receipt", "source-wakeup-before-job", "job-before-inbox-cas"])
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
        _tool("send_message_to_session", {"target_session_id": target_session, "content": "matrix-private-message"}, "call_matrix_send"),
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
                assert connection.execute("SELECT COUNT(*) FROM runtime_execution_wakeups").fetchone()[0] == 1
                assert connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 1
                if case.barrier_stage == "after_wakeup":
                    assert connection.execute("SELECT state,dispatch_generation FROM runtime_execution_wakeups").fetchall() == [("pending", 0)]
                    assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0
            if case.barrier_stage == "after_job":
                await _completed(case.client, marker["binding"]["job_id"])
    def upgrade_ordinary_communication() -> None:
        # 从真实旧合同的路由中／已接受状态构造精确 v25 字段集合。
        # 普通请求预像在 v26 不变；不能让 v26 新字段参与这次对账。
        controls = [node / CONTROL_DATABASE_NAME for node in (source_node, target_node)]
        for path in controls:
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.executescript("""
                    BEGIN;
                    DROP TABLE communication_withdrawal_results;
                    DROP TABLE communication_withdrawals;
                    DROP TRIGGER communication_inbox_assign_sequence;
                    DROP INDEX communication_inbox_acceptance_sequence;
                    DROP INDEX communication_inbox_pending_scope;
                    DROP INDEX communication_inbox_bound_job;
                    DROP INDEX communication_inbox_bound_admission;
                    DROP INDEX collaboration_fanouts_pending_target;
                    ALTER TABLE communication_inbox DROP COLUMN acceptance_sequence;
                    ALTER TABLE communication_inbox DROP COLUMN collaboration_json;
                    ALTER TABLE communication_outbox DROP COLUMN collaboration_json;
                    PRAGMA user_version=25;
                """)
        boxteam_home = case.workspace.parent / "boxteam-home"
        result = prepare_startup_migrations(
            boxteam_home=boxteam_home, project_root=Path.cwd(),
            gateway_root=boxteam_home / "state/gateway", workspaces=(case.workspace,),
        )["thread_collaboration"]
        assert result["state"] == "completed", result
        migration, = result["migrations"]
        backups = sorted(Path(migration["backup_root"]).glob("db-*.before.sqlite"))
        assert len(backups) == len(controls)
        for backup in backups:
            with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as connection:
                assert connection.execute("PRAGMA user_version").fetchone() == (25,)
        for path in controls:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                assert connection.execute("PRAGMA user_version").fetchone() == (26,)
        assert target_context_snapshot() == target_context_before
        case.record("v25-to-v26-startup", result)

    await case.hard_restart(before_start=upgrade_ordinary_communication if case.barrier_stage == "after_receipt" else None)
    # 恢复 owner 主动收敛；此前和此循环中都没有 read/wait 调用。
    async with asyncio.timeout(40):
        while True:
            with closing(SessionControlStore(source_node / CONTROL_DATABASE_NAME)) as store:
                recovered_outbox = store.get_communication_outbox(outbox.send_operation_id)
            with closing(SessionControlStore(target_node / CONTROL_DATABASE_NAME)) as store:
                try:
                    recovered_inbox = store.get_communication_inbox(communication_id)
                except KeyError:
                    recovered_inbox = None
            if recovered_outbox.state == "target_accepted" and recovered_inbox is not None and recovered_inbox.state == "execution_bound":
                break
            await asyncio.sleep(0.02)
    assert recovered_outbox.payload_hash == outbox.payload_hash
    assert recovered_inbox.payload_hash == outbox.payload_hash
    receipt = json.loads(recovered_outbox.latest_receipt)
    assert receipt["admission_id"] == recovered_inbox.admission_id
    if case.barrier_stage == "after_job":
        assert recovered_inbox.job_id == marker["binding"]["job_id"]
        assert recovered_inbox.execution_id == marker["binding"]["execution_id"]
    database = case.main_thread_node(target_session) / "rollout/index.sqlite"
    async with asyncio.timeout(40):
        while True:
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
                outcome = connection.execute("SELECT outcome FROM executions WHERE execution_id = ?", (recovered_inbox.execution_id,)).fetchone()[0]
            if outcome != "unknown":
                assert outcome == "completed", outcome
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
        assert connection.execute("SELECT execution_id,execution_origin,turn_id FROM executions").fetchall() == [(recovered_inbox.execution_id, "turn", recovered_inbox.turn_id)]
        assert connection.execute("SELECT turn_id FROM turn_records").fetchall() == [(recovered_inbox.turn_id,)]
        assert connection.execute("SELECT source_id,job_id FROM runtime_execution_wakeups").fetchall() == [(communication_id, recovered_inbox.job_id)]
    assert "matrix-private-message" in json.dumps(case.request(target_calls[-1])["messages"], ensure_ascii=False)
    case.record("crash-window", {"stage": case.barrier_stage, "marker": marker, "source_before": asdict(outbox), "source_after": asdict(recovered_outbox), "target_after": asdict(recovered_inbox), "target_execution_outcome": outcome})


@pytest.mark.asyncio
async def test_c3_real_reverse_channel_question_and_reply(communication_triad) -> None:
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, target = nodes["b"], nodes["c"]
    source_session = await create_session(source.client, "C3 B source")
    target_session = await create_session(target.client, "C3 C target")
    control = case.replay.control
    control.arm_match("c3-target", "thread.runtime.acquired", {"session_id": target_session})
    first_call, = await case.plan(source, source_session, [_tool("send_message_to_session", {
        "target_session_id": session_resource_uri(target.workspace_id, target_session, gateway_authority=target.gateway_id),
        "kind": "question", "content": "c3-question",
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
        reply_target_uri = session_resource_uri(source.workspace_id, source_session, gateway_authority=source.gateway_id)
        target_calls = await case.plan(target, target_session, [
            {"content": "这条普通正文不会投递给提问方"},
            _tool("send_message_to_session", {
                "target_session_id": reply_target_uri,
                "kind": "reply", "reply_to_communication_id": question_receipt["communication_id"],
                "content": "c3-reply-from-C",
            }, "call_c3_reply"), {"content": "c3-C-completed"},
        ])
        source_calls = await case.plan(source, source_session, [
            _tool("wait_for_session", {"target_session_id": target_session,
                  "communication_id": question_receipt["communication_id"], "timeout_seconds": 30}, "call_c3_wait"),
            {"content": "c3-B-source-completed"}, {"content": "c3-B-reply-seen"},
        ])
    finally:
        control_request(json.loads(control.environment["BOXTEAM_E2E_TEST_CONTROL"]), {"action": "release_match", "barrier_id": "c3-target"})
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
        assert f"target_session_id={reply_target_uri}" in wire
        assert "kind=reply" in wire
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
        assert answer.state == question.state == "execution_bound"
        reply_job = await _completed(source.client, answer.job_id)
        target_job = await _completed(target.client, question.job_id)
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
async def test_old_federation_handshake_keeps_real_send_and_wait(communication_triad) -> None:
    case = communication_triad
    sender, receiver = case.nodes["b"], case.nodes["c"]
    source_session = await create_session(sender.client, "旧握手验收来源")
    target_session = await create_session(receiver.client, "旧握手验收目标")

    async def address(node, session_id: str) -> dict[str, str]:
        response = await node.client.get(f"/api/v1/sessions/{session_id}/main-thread")
        return {"gateway_id": node.gateway_id, "workspace_id": node.workspace_id, "session_id": session_id,
                "thread_id": response.raise_for_status().json()["data"]["thread_id"]}

    async def send_user(text: str) -> dict[str, object]:
        started = await sender.client.post(f"/api/v1/sessions/{source_session}/messages",
                                           json=with_message_run_operation_id({
                                               "message": {"content": text}, "run": {"agent_id": "default"},
                                           }))
        return await _completed(sender.client, started.raise_for_status().json()["data"]["job_id"])

    source, target = await address(sender, source_session), await address(receiver, target_session)
    uri = session_resource_uri(receiver.workspace_id, target_session, gateway_authority=receiver.gateway_id)
    rejected_id = "comm_" + "9" * 32
    refused = await sender.client.post("/api/gateway/federation/relay", json={
        "operation": "thread_interrupt_then_send", "target": target, "body": {
            "source": source, "target": target, "communication_id": rejected_id,
            "request_id": "legacy-interrupt-proof", "payload": {"kind": "result", "content": "不应交给 Backend"},
            "directed": {"mode": "interrupt_then_send", "execution_id": "legacy-target",
                         "source_execution_id": "legacy-source"},
        },
    })
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == FEDERATION_CAPABILITY_DENIED, refused.text
    assert refused.json()["detail"]["detail"].get("delivery") is None, refused.text

    target_call, = await case.plan(receiver, target_session, [{"content": "通过旧握手的回复"}])
    send_call, _ = await case.plan(sender, source_session, [
        _tool("send_message_to_session", {"target_session_id": uri, "content": "旧握手下的普通消息"}, "call_legacy_send"),
        {"content": "已发送"},
    ])
    await send_user("触发普通发送")
    receipt = json.loads(case.tool_result(source_session, send_call + ":tool-call:call_legacy_send")["content"])
    wait_call, _ = await case.plan(sender, source_session, [
        _tool("wait_for_session", {"target_session_id": uri, "communication_id": receipt["communication_id"],
                                  "timeout_seconds": 30}, "call_legacy_wait"),
        {"content": "已观察目标完成"},
    ])
    await send_user("读取旧协议里的等待结果")
    waited = json.loads(case.tool_result(source_session, wait_call + ":tool-call:call_legacy_wait")["content"])
    assert waited["status"] == "completed", waited
    node = await receiver.session_node(target_session)
    with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store:
        with pytest.raises(KeyError):
            store.get_communication_inbox(rejected_id)
        incoming = store.get_communication_inbox(receipt["communication_id"])
        assert incoming.source_thread_id == source["thread_id"] and incoming.target_thread_id == target["thread_id"]
        assert incoming.state == "execution_bound"
    assert "旧握手下的普通消息" in json.dumps(case.request(target_call)["messages"], ensure_ascii=False)
    (case.artifacts / "legacy-federation-capabilities.json").write_text(json.dumps({
        "refused": refused.json(), "accepted": asdict(incoming), "wait": waited,
        "channels": {key: value.channels() for key, value in case.nodes.items()},
    }, ensure_ascii=False, indent=2), encoding="utf-8")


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
    path = "/api/gateway/config/sources/gateway_mutable_override"
    timings = []

    async def policy(revision: str, *capabilities: str) -> None:
        before = (await receiver.client.get("/api/gateway/config/reload-status")).raise_for_status().json()["data"]["revision"]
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
                current = (await receiver.client.get("/api/gateway/config/reload-status")).raise_for_status().json()["data"]
                if current["healthy"] and current["revision"] != before:
                    return
                await asyncio.sleep(.05)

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
    ])
    control = case.replay.control
    control.arm(running_call, "model.response_ready")
    try:
        running = await receiver.client.post(f"/api/v1/sessions/{target_session}/messages", json=with_message_run_operation_id({
            "message": {"content": "初始化目标执行"}, "run": {"agent_id": "default"},
        }))
        assert running.status_code == 200, running.text
        await asyncio.to_thread(control.acknowledged, running_call, "model.response_ready", 40)
        await policy("ordinary-and-activity", "send", "thread_activity")
        first = await relay("thread_activity")
        assert first.status_code == 200, first.text
        activity = first.json()["data"]
        assert activity["interrupt_blocker"] == "not_authorized" and activity["steer_blocker"] == "not_authorized"
        ordinary = "comm_" + "6" * 32
        ordinary_result = await relay("send", communication_id=ordinary, request_id="remote-ordinary",
                                      payload={"content": "普通发送获准", "kind": "result"})
        assert ordinary_result.status_code == 200, ordinary_result.text
        reply = "comm_" + "7" * 32
        reply_refusal = await relay("reply", communication_id=reply, request_id="remote-reply-denied",
                                    payload={"content": "不同授权的回复", "kind": "reply", "reply_to_communication_id": ordinary})
        assert reply_refusal.status_code == 403, reply_refusal.text
        # 不设独立 withdraw 策略；按普通 send 权限撤回。
        withdrawal = await relay("thread_withdraw", communication_id=ordinary)
        assert withdrawal.status_code == 200 and withdrawal.json()["data"]["outcome"] == "withdrawn", withdrawal.text
        directed = "comm_" + "8" * 32
        action = {"communication_id": directed, "request_id": "remote-interrupt-proof",
                  "payload": {"content": "允许后，恢复只能派发一次", "kind": "result"},
                  "directed": {"mode": "interrupt_then_send", "execution_id": activity["execution"]["execution_id"],
                               "source_execution_id": "remote-source"}}
        denied = await relay("thread_interrupt_then_send", **action)
        assert denied.status_code == 403 and denied.json()["detail"]["detail"].get("delivery") is None, denied.text
        node = await receiver.session_node(target_session)
        with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store, pytest.raises(KeyError):
            store.get_communication_inbox(directed)
        await policy("permit-original-interrupt", "send", "thread_activity", "thread_interrupt_then_send")
        phase = "communication.target.accepted"
        control.arm(directed, phase)
        pending = asyncio.create_task(relay("thread_interrupt_then_send", **action))
        try:
            await asyncio.to_thread(control.acknowledged, directed, phase, 10)
            async with asyncio.timeout(10):
                while True:
                    committed = await relay("thread_activity", communication_id=directed)
                    assert committed.status_code == 200, committed.text
                    if committed.json()["data"]["interrupt_state"] in {"accepted", "boundary_satisfied"}:
                        break
                    await asyncio.sleep(.05)
            await policy("revoke-original-interrupt", "send", "thread_activity")
        finally:
            control.release(directed, phase)
            refused = await pending
        assert refused.status_code == 403 and refused.json()["detail"]["detail"]["delivery"] == "unconfirmed", refused.text
        await policy("restore-original-interrupt", "send", "thread_activity", "thread_interrupt_then_send")
        reconciled = await relay("thread_interrupt_then_send", **action)
        assert reconciled.status_code == 200, reconciled.text
        async with asyncio.timeout(15):
            while True:
                with closing(SessionControlStore(node / CONTROL_DATABASE_NAME, read_only=True)) as store:
                    original = store.get_communication_inbox(directed)
                if original.state == "execution_bound":
                    break
                assert original.state == "target_accepted", original
                await asyncio.sleep(.05)
        assert reconciled.json()["data"]["admission_id"] == original.admission_id
        assert original.source_gateway_id == sender.gateway_id and original.source_thread_id == source["thread_id"]
        await _completed(receiver.client, original.job_id)
        assert "允许后，恢复只能派发一次" in json.dumps(case.request(accepted_call)["messages"], ensure_ascii=False)
        (case.artifacts / "remote-collaboration-policy.json").write_text(json.dumps({
            "denied": denied.json(), "revoked_after_acceptance": refused.json(), "reconciled": reconciled.json(),
            "receipt": asdict(original), "channels": {key: value.channels() for key, value in case.nodes.items()},
            "timings": timings,
        }, ensure_ascii=False, indent=2))
    finally:
        control.release(running_call, "model.response_ready")
