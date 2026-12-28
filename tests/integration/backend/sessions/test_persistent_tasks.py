"""持久任务经公开 API 形成状态，再核对真实 source、模型请求及进程恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Literal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.agents import agent_factory, tool_set_producer
from app.core.job_event_bus import EventType
from app.core.path_utils import get_session_path_resolver
from app.core.resource_uri import thread_resource_uri
from app.domain.itemized.epoch.prefix_epoch import EpochReason
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.persistent_tasks import goal as goal_context
from tests.harness.performance.report import distribution
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    ModelReplayCase,
    RestartRuntimeSourceCase,
    RuntimeSourceCase,
    _composer_job,
    _job,
    _send,
    _tool_reply,
    _wire_text,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    restart_source_case as restart_source_case,  # noqa: PLC0414 - 按当前文件隔离
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 按当前文件隔离
)
from tests.support.api_helpers import create_session, wait_for_opened_message
from tests.support.e2e_control.harness import control_request
from tests.support.goal_control import goal_control_payload
from tests.support.sealed_request_audit import assert_ordinary_dispatch
from tests.support.session_navigation.http_operations import submit_navigation_operation

ROOT = "/api/v1/persistent-tasks"


def _release_match(case: ModelReplayCase, barrier_id: str) -> None:
    control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
        "action": "release_match", "barrier_id": barrier_id,
    })


def _configuration(target: str, mode: Literal["context_only", "queue", "start_or_steer_turn", "mailbox"] = "context_only") -> dict:
    return {
        "name": "服务就绪", "trigger": {"type_id": "builtin.manual", "version": "1", "interval_seconds": None,
                                      "expression": None, "timezone": "UTC", "source_uri": None},
        "condition": {"type_id": "builtin.always", "version": "1", "script": None, "rule": None, "model": None},
        "context": {"type_id": "builtin.literal", "version": "1", "mode": "event", "content": "task-original-private：服务已经就绪。"},
        "action": {"type_id": "builtin.runtime_source", "version": "1", "target_uri": target,
                   "delivery_mode": mode},
        "policies": {"completion": "continuous", "misfire": "skip", "match_mode": "each_match"}, "token_budget": None,
    }


async def _post(case: ModelReplayCase, path: str, payload: dict) -> dict:
    response = await case.client.post(path, json=payload)
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    if path.endswith("/checks") and response.json()["data"]["phase"] == "pending":
        assert response.json()["data"]["request_id"] == response.json()["request_id"]
    return response.json()["data"]


async def _target(case: ModelReplayCase) -> tuple[str, str, str]:
    session_id = await create_session(case.client, "持久任务目标")
    response = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
    assert response.status_code == 200, response.text
    thread_id = response.json()["data"]["thread_id"]
    response = await case.client.get("/api/v1/workspace")
    assert response.status_code == 200, response.text
    workspace_id = response.json()["data"]["workspace_id"]
    return session_id, thread_id, thread_resource_uri(workspace_id, session_id, thread_id)


async def _create(case: ModelReplayCase, configuration: dict, key: str = "create") -> dict:
    return await _post(case, ROOT, {"idempotency_key": key, "configuration": configuration, "enabled": True})


async def _check(case: ModelReplayCase, task: dict, key: str = "check", *, check_only: bool = False) -> dict:
    return await _post(case, f"{ROOT}/{task['task_id']}/checks", {
        "expected_revision": task["revision"], "idempotency_key": key, "check_only": check_only,
    })


async def _run(case: ModelReplayCase, task: dict, run: dict, phase: str = "delivered") -> dict:
    async with asyncio.timeout(30):
        while True:
            response = await case.client.get(f"{ROOT}/{task['task_id']}/runs")
            assert response.status_code == 200, response.text
            actual, = [row for row in response.json()["data"]["items"] if row["run_id"] == run["run_id"]]
            if actual["phase"] not in {"pending", "checking", "delivering"}:
                assert actual["phase"] == phase, actual
                detail = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
                assert detail.status_code == 200, detail.text
                return detail.json()["data"]["run"]
            await asyncio.sleep(0.02)


async def _control(case: ModelReplayCase, task: dict, action: str) -> dict:
    return await _post(case, f"{ROOT}/{task['task_id']}/control", {
        "expected_revision": task["revision"], "action": action,
    })


async def _run_input(
    case: ModelReplayCase, run: dict, *, wait_for: Literal["job_id", "model_call_id"] | None = "job_id",
) -> dict:
    """按所需事实等候正式回执。Job 领取、上游实收、本地调用登记可以先后完成。"""
    async with asyncio.timeout(30):
        while True:
            response = await case.client.get(f"{ROOT}/{run['task_id']}/runs/{run['run_id']}")
            assert response.status_code == 200, response.text
            receipt = response.json()["data"]["input_receipt"]
            assert receipt is not None
            if wait_for is None or receipt[wait_for] is not None:
                return receipt
            assert receipt["disposition"] in {"queued", "pending_steering"} or (
                wait_for == "model_call_id" and receipt["disposition"] == "applied"
            ), receipt
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_task_queue_reorders_before_user_and_new_input_preserves_order(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session, thread, target_uri = await _target(case)
    configuration = _configuration(target_uri, "queue")
    del configuration["action"]["delivery_mode"]
    task = await _create(case, configuration)
    assert task["configuration"]["action"]["delivery_mode"] == "queue"
    root = f"/api/v1/sessions/{session}/threads/{thread}"
    queue = f"/api/v1/sessions/{session}/pending-requests"
    controls = f"/api/v1/jobs/control?session_id={session}&thread_id={thread}"
    paused = await _post(case, controls, {"action": "pause", "operation_id": uuid4().hex})
    run = await _run(case, task, await _check(case, task))
    accepted = await _run_input(case, run, wait_for=None)
    assert accepted["job_id"] is accepted["execution_id"] is None and accepted["disposition"] == "queued"
    first_user = await _send(case, session, "U1")
    first_page = (await case.client.get(queue, params={"thread_id": thread})).raise_for_status().json()["data"]
    first, scheduled = first_page["requests"]
    assert first["message_id"] == first_user["message_id"] and scheduled["message_id"] == accepted["message_id"]
    assert scheduled["reorderable"] and scheduled["withdrawable"] and not scheduled["editable"]
    expected = [scheduled["message_id"], first["message_id"]]
    ordered = (await case.client.put(f"{root}/pending-requests/order", json={
        "message_ids": expected, "expected_thread_revision": first_page["thread_revision"],
    })).raise_for_status().json()["data"]
    assert [entry["message_id"] for entry in ordered["requests"]] == expected
    second_user = await _send(case, session, "U2")
    expected.append(second_user["message_id"])
    page = (await case.client.get(queue, params={"thread_id": thread})).raise_for_status().json()["data"]
    assert [entry["message_id"] for entry in page["requests"]] == expected
    assert all(entry["job_id"] is None for entry in page["requests"])
    assert case.requests() == []
    calls = await case.plan(session, [{"content": label} for label in ("处理 T", "处理 U1", "处理 U2")])
    store = case.container.persistent_task_service.runtime.store
    queue_owner = case.container.execution_queue_service
    claim = AsyncMock(wraps=queue_owner.claim)
    looked_up = []

    def no_source_evidence(task_id: str, run_id: str) -> None:
        looked_up.append((task_id, run_id))

    with monkeypatch.context() as fault:
        # 只延迟原来源的裁决，使用真实队列、Gateway 和模型传输。
        fault.setattr(store, "can_adopt_input", no_source_evidence)
        fault.setattr(queue_owner, "claim", claim)
        await _post(case, controls, {"action": "resume", "expected_execution_id": None, "expected_pause_id": paused["pause_id"]})
        assert looked_up and set(looked_up) == {(task["task_id"], run["run_id"])}
        attempts = claim.await_count
        assert attempts > 0
        for _ in range(2):
            waiting = (await case.client.get(queue, params={"thread_id": thread})).raise_for_status().json()["data"]
            assert [entry["message_id"] for entry in waiting["requests"]] == expected
            assert all(entry["job_id"] is None for entry in waiting["requests"])
            assert waiting["requests"][0]["waiting_reason"] == "等待派发条件就绪"
        # 待发页可读取来源资格来显示转引导权限，但不能触发领取。
        assert claim.await_count == attempts and case.requests() == []
    # 与已就绪来源相同，由调度的原 deferred 唤醒入口推进。
    await case.container.job_service.resume_deferred_dispatches()
    await _job(case, (await _run_input(case, run))["job_id"])
    await _composer_job(case, first_user)
    await _composer_job(case, second_user)
    assert case.call_count(session, thread) == 3
    assert "task-original-private" in _wire_text(case.request(calls[0])["messages"][-1]["content"])
    assert [case.request(call)["messages"][-1]["content"] for call in calls[1:]] == ["U1", "U2"]
    assert case.sql(session, thread, "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(0,)]
    case.write_actual("task-queue-manual-order", {
        "before": first_page, "after": page, "waiting": waiting, "claim_attempts": attempts, "requests": case.requests(),
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_task_steering_shares_adoption_without_charging_the_entire_turn(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session, thread, uri = await _target(case)
    queue_task = await _create(case, _configuration(uri, "queue"), "converted-task")
    direct = _configuration(uri, "start_or_steer_turn")
    direct["context"]["content"] = "原生引导任务正文"
    steer_task = await _create(case, direct, "direct-task")
    first, boundary = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "task-boundary"),
        {"content": "完成原用户轮。"},
    ], usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10})
    tool = f"{first}:tool-call:task-boundary"
    tool_phase = "canonical.tool_result.before_commit"
    case.control.arm(tool, tool_phase)
    case.control.arm(boundary, "model.response_ready")
    try:
        user = await _send(case, session, "在工具完成后处理后续引导。")
        await asyncio.to_thread(case.control.acknowledged, tool, tool_phase, 25)
        queued = await _run(case, queue_task, await _check(case, queue_task))
        started = await _run(case, steer_task, await _check(case, steer_task))
        normal = await _run_input(case, queued, wait_for=None)
        steered = await _run_input(case, started, wait_for=None)
        assert normal["disposition"] == "queued" and steered["disposition"] == "pending_steering"
        pending_payloads = (
            "SELECT COUNT(*) FROM composer_input_payloads p JOIN execution_queue q "
            "ON q.composer_received_commit_id=p.received_commit_id WHERE q.composer_operation_id IN (?,?)"
        )
        operations = (queued["delivery"]["input_operation_id"], started["delivery"]["input_operation_id"])
        assert case.sql(session, thread, pending_payloads, operations) == [(2,)]
        pending = (await case.client.get(f"/api/v1/sessions/{session}/pending-requests",
                                         params={"thread_id": thread})).raise_for_status().json()["data"]
        converted = (await case.client.post(
            f"/api/v1/sessions/{session}/threads/{thread}/pending-requests/{normal['message_id']}/steer",
            json={"operation_id": "steer-task", "expected_thread_revision": pending["thread_revision"]},
        )).raise_for_status().json()["data"]
        assert converted["operation_id"] == queued["delivery"]["input_operation_id"]
        assert converted["disposition"] == "pending_steering" and converted["job_id"] is None
        assert case.call_count(session, thread) == 1
        case.control.release(tool, tool_phase)
        await asyncio.to_thread(case.control.acknowledged, boundary, "model.response_ready", 25)
        receipts = [await _run_input(case, run, wait_for="model_call_id") for run in (queued, started)]
        assert all(receipt["disposition"] == "applied" and receipt["job_id"] == user["job_id"]
                   and receipt["model_call_id"] == boundary for receipt in receipts), (receipts, boundary)
        assert receipts[0]["assembly_id"] == receipts[1]["assembly_id"]
        assert case.sql(session, thread, pending_payloads, operations) == [(0,)]
        request = _wire_text(case.request(boundary)["messages"])
        assert request.count("task-original-private") == request.count("原生引导任务正文") == 1
        assert case.sql(session, thread, "SELECT COUNT(*) FROM executions") == [(1,)]
        stopped = await _control(case, queue_task, "terminate")
        assert stopped["lifecycle"] == "terminated"
        running = await case.client.get(f"/api/v1/jobs/{user['job_id']}")
        assert running.raise_for_status().json()["data"]["status"] == "running"
        case.control.release(boundary, "model.response_ready")
        await _job(case, user["job_id"])
        for task in (queue_task, steer_task):
            state = (await case.client.get(f"{ROOT}/{task['task_id']}")).raise_for_status().json()["data"]
            assert state["tokens_used"] == 0
        case.write_actual("task-steering-shared", {"receipts": receipts, "request": case.request(boundary)})
    finally:
        case.control.release(tool, tool_phase)
        case.control.release(boundary, "model.response_ready")


@pytest.mark.asyncio
async def test_component_validation_revision_and_real_dry_run(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    configuration = _configuration(target)
    invalid = []
    missing = deepcopy(configuration)
    del missing["condition"]
    invalid.append(missing)
    for key, field, value in (("condition", "version", "99"), ("condition", "type_id", "unknown"),
                              ("condition", "type_id", "builtin.script"),
                              ("trigger", "type_id", "builtin.cron")):
        candidate = deepcopy(configuration)
        candidate[key][field] = value
        invalid.append(candidate)
    for candidate in invalid:
        response = await case.client.post(ROOT, json={"idempotency_key": "invalid", "configuration": candidate})
        assert response.status_code == 422, response.text
    assert (await case.client.get(ROOT)).json()["data"]["items"] == []
    task = await _create(case, configuration)
    assert await _create(case, configuration) == task
    conflict = deepcopy(configuration)
    conflict["name"] = "不同创建内容"
    response = await case.client.post(ROOT, json={"idempotency_key": "create", "configuration": conflict})
    assert response.status_code == 409, response.text
    run = await _check(case, task, check_only=True)
    actual = await _run(case, task, run, "checked")
    assert actual["decision"] == {"decision": "proceed", "reason": "无附加条件，始终通过", "result": {}}
    assert actual["delivery"] is None and actual["error"] is None
    assert await _check(case, task, check_only=True) == actual
    response = await case.client.post(f"{ROOT}/{task['task_id']}/checks", json={
        "idempotency_key": "check", "expected_revision": task["revision"], "check_only": False,
    })
    assert response.status_code == 409, response.text
    response = await case.client.put(f"{ROOT}/{task['task_id']}", json={
        "expected_revision": task["revision"], "configuration": conflict,
    })
    assert response.status_code == 200, response.text
    updated = response.json()["data"]
    assert (updated["revision"], updated["definition_revision"]) == (2, 2)
    assert updated["configuration"] == conflict
    summary, = (await case.client.get(f"{ROOT}/{task['task_id']}/runs")).json()["data"]["items"]
    assert summary["run_id"] == actual["run_id"] and summary["definition_revision"] == actual["definition_revision"]
    assert "result" not in summary["decision"] and "trigger_payload" not in summary
    response = await case.client.post(f"{ROOT}/{task['task_id']}/control", json={"expected_revision": 1, "action": "pause"})
    assert response.status_code == 409, response.text
    paused = await _control(case, updated, "pause")
    assert (paused["revision"], paused["definition_revision"], paused["lifecycle"]) == (3, 2, "paused")
    response = await case.client.post(f"{ROOT}/{task['task_id']}/checks", json={"expected_revision": 3, "idempotency_key": "paused"})
    assert response.status_code == 409, response.text
    trial = await _check(case, paused, "paused-trial", check_only=True)
    await _run(case, paused, trial, "checked")
    resumed = await _control(case, paused, "resume")
    terminated = await _control(case, resumed, "terminate")
    assert (terminated["lifecycle"], terminated["revision"], terminated["definition_revision"]) == ("terminated", 5, 2)
    assert await case.container.job_service.list(session_id=session_id) == []
    assert case.call_count(session_id, thread_id) == 0 and case.requests() == []
    assert (await case.client.get(ROOT + "/missing")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("context_mode", ["event", "state"])
async def test_context_only_task_is_saved_once_and_real_user_consumes_it(source_case: RuntimeSourceCase, context_mode: str) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    configuration = _configuration(target)
    configuration["context"]["mode"] = context_mode
    configuration["policies"]["completion"] = "after_delivery"
    task = await _create(case, configuration)
    run = await _check(case, task)
    actual = await _run(case, task, run)
    assert actual["delivery"]["state"] == "saved"
    assert actual["delivery"]["job_id"] is None and actual["delivery"]["execution_id"] is None
    assert await _check(case, task) == actual
    assert await case.container.job_service.list(session_id=session_id) == []
    assert (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]["lifecycle"] == "complete"
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM executions") == [(0,)]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(0,)]
    endpoint = f"{ROOT}/{task['task_id']}/runs/{run['run_id']}"
    response = await case.client.get(endpoint)
    assert response.status_code == 200, response.text
    before = response.json()["data"]
    assert before["configuration"] == task["configuration"]
    assert before["work_target"] == {"session_id": session_id, "thread_id": thread_id, "uri": task["configuration"]["action"]["target_uri"]}
    assert "task-original-private" in before["action_content"]
    assert before["consumption"] is None and before["execution_outcome"] is None
    call, = await case.plan(session_id, [{"content": "已读取任务状态。"}])
    accepted = await _send(case, session_id, "读取当前服务状态。")
    await _job(case, accepted["job_id"])
    assert _wire_text(case.request(call)["messages"]).count("task-original-private") == 1
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(1,)]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM item_catalog WHERE item_id=?",
                    (actual["delivery"]["item_id"],)) == [(1,)]
    response = await case.client.get(endpoint)
    assert response.status_code == 200, response.text
    consumed = response.json()["data"]
    assert consumed["configuration"] == before["configuration"] and consumed["action_content"] == before["action_content"]
    proof = consumed["consumption"]
    assert proof is not None
    assert proof["request_hash"] is None
    assert case.sql(session_id, thread_id, "SELECT m.execution_id,m.model_call_id,a.assembly_id,a.request_hash "
                    "FROM model_calls m JOIN context_assemblies a USING(assembly_id) WHERE m.dispatch_state='completed'") == [(
        proof["execution_id"], proof["model_call_id"], proof["assembly_id"], proof["request_hash"],
    )]
    assert consumed["execution_outcome"] is None
    samples = []
    for _ in range(21):
        started = perf_counter()
        observed = await case.client.get(endpoint)
        envelope = observed.json()
        elapsed_ms = (perf_counter() - started) * 1000
        assert observed.status_code == 200 and envelope["data"] == consumed
        assert observed.headers["X-Request-ID"] == envelope["request_id"]
        samples.append({"elapsed_ms": elapsed_ms, "response_bytes": len(observed.content),
                        "request_id": envelope["request_id"]})
    warm = distribution([sample["elapsed_ms"] for sample in samples[1:]])
    case.write_actual("context-only-task", {
        "task": task, "run": actual, "request": case.request(call),
        "detail_first": samples[0], "detail_warm": samples[1:], "detail_distribution": warm,
    })
    assert warm["p95_ms"] <= 500 and warm["max_ms"] <= 1500, warm


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_published_reminder_is_read_at_next_tool_boundary_of_same_execution(
    source_case: RuntimeSourceCase,
) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target))
    held = _tool_reply("read_file", {"path": "README.md"}, "hold-reminder-tool")
    parallel = _tool_reply("read_file", {"path": "README.md"}, "parallel-reminder-tool")
    parallel["tool_calls"][0]["index"] = 1
    first, follow_up, final = await case.plan(session_id, [
        {"tool_calls": [*held["tool_calls"], *parallel["tool_calls"]]},
        _tool_reply("read_file", {"path": "README.md"}, "after-reminder-tool"),
        {"content": "已读取服务就绪提醒。"},
    ])
    hold = first + ":tool-call:hold-reminder-tool"
    phase = "canonical.tool_result.before_commit"
    case.control.arm(hold, phase)
    try:
        accepted = await _send(case, session_id, "执行工具后继续。")
        await asyncio.to_thread(case.control.acknowledged, hold, phase, 25)
        run = await _check(case, task)
        delivered = await _run(case, task, run)
        assert delivered["delivery"]["state"] == "saved"
        assert delivered["delivery"]["job_id"] is None
        endpoint = f"{ROOT}/{task['task_id']}/runs/{run['run_id']}"
        before = (await case.client.get(endpoint)).raise_for_status().json()["data"]
        assert before["consumption"] is None
        original = case.request(first)["messages"]
        assert "task-original-private" not in _wire_text(original)
    finally:
        case.control.release(hold, phase)
    await _job(case, accepted["job_id"])
    messages = case.request(follow_up)["messages"]
    assert _wire_text(messages).count("task-original-private") == 1
    tools = {message["tool_call_id"]: i for i, message in enumerate(messages) if message["role"] == "tool"}
    reminder_index = next(i for i, message in enumerate(messages) if "task-original-private" in _wire_text(message))
    assert tools.keys() == {"hold-reminder-tool", "parallel-reminder-tool"}
    assert reminder_index > max(tools.values())
    final_messages = case.request(final)["messages"]
    assert final_messages[:len(messages)] == messages
    assert _wire_text(final_messages).count("task-original-private") == 1
    assert case.request(first)["messages"] == original
    proof = (await case.client.get(endpoint)).raise_for_status().json()["data"]["consumption"]
    assert case.sql(session_id, thread_id, "SELECT execution_id,job_id FROM executions") == [
        (proof["execution_id"], accepted["job_id"]),
    ]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(1,)]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(0,)]
    case.write_actual("reminder-at-tool-boundary", {"before": before, "consumption": proof, "first": original, "following": messages})


@pytest.mark.asyncio
async def test_session_task_query_uses_current_goal_work_judge_and_trigger_references(source_case: RuntimeSourceCase) -> None:
    case = source_case
    work_id, _, work_uri = await _target(case)
    judge_id, _, judge_uri = await _target(case)
    other_id, _, other_uri = await _target(case)
    response = await case.client.put(f"/api/v1/sessions/{work_id}/goal", json=await goal_control_payload(case.client, work_id, {"objective": "会话关联目标", "status": "paused"}))
    assert response.status_code == 200, response.text
    goal = response.json()["data"]["goal"]
    configuration = _configuration(work_uri)
    configuration["condition"] = {"type_id": "builtin.model", "version": "1", "model": {"thread_uri": judge_uri, "instruction": "只在触发后判断"}}
    task = await _create(case, configuration)
    source_configuration = _configuration(other_uri)
    source_configuration["trigger"].update({"type_id": "builtin.execution_end", "source_uri": judge_uri})
    source_task = await _create(case, source_configuration, key="execution-source")

    async def related(session_id: str) -> dict:
        response = await case.client.get(ROOT, params={"session_id": session_id})
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        return {item["task_id"]: item for item in response.json()["data"]["items"]}

    assert set(await related(work_id)) == {goal["goal_id"], task["task_id"]}
    assert set(await related(judge_id)) == {task["task_id"], source_task["task_id"]}
    assert set(await related(other_id)) == {source_task["task_id"]}
    assert (await related(work_id))[goal["goal_id"]]["goal"] == goal
    changed = deepcopy(task["configuration"])
    changed["action"]["target_uri"] = other_uri
    response = await case.client.put(f"{ROOT}/{task['task_id']}", json={"expected_revision": task["revision"], "configuration": changed})
    assert response.status_code == 200, response.text
    assert set(await related(work_id)) == {goal["goal_id"]}
    assert set(await related(other_id)) == {task["task_id"], source_task["task_id"]}
    assert case.requests() == []


@pytest.mark.asyncio
async def test_run_inspection_uses_frozen_definition_after_target_and_content_edit(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target))
    run = await _run(case, task, await _check(case, task))
    other_session, other_thread, other_target = await _target(case)
    changed = deepcopy(task["configuration"])
    changed["name"] = "更新后的任务"
    changed["context"]["content"] = "later-private：新输入不得冒充原运行"
    changed["action"]["target_uri"] = other_target
    response = await case.client.put(f"{ROOT}/{task['task_id']}", json={"expected_revision": task["revision"], "configuration": changed})
    assert response.status_code == 200, response.text
    response = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
    assert response.status_code == 200, response.text
    detail = response.json()["data"]
    assert detail["configuration"] == task["configuration"] and detail["run"] == run
    assert detail["check_input"]["context"] == task["configuration"]["context"]
    assert detail["work_target"]["session_id"] == session_id and detail["work_target"]["thread_id"] == thread_id
    assert "task-original-private" in detail["action_content"] and "later-private" not in detail["action_content"]
    other_task = await _create(case, _configuration(other_target), key="other-task")
    assert (await case.client.get(f"{ROOT}/{other_task['task_id']}/runs/{run['run_id']}")).status_code == 404
    assert case.requests() == []
    case.write_actual("run-inspection-frozen", {"detail": detail, "other_target": [other_session, other_thread]})


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_after_delivery_task_runs_accepted_work_after_automatic_completion(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    configuration = _configuration(target, "queue")
    configuration["policies"]["completion"] = "after_delivery"
    task = await _create(case, configuration)
    tool_call_id = "task-read"
    user_call, task_call, task_result_call, following_call = await case.plan(session_id, [
        {"content": "用户工作完成"},
        _tool_reply("read_file", {"path": "README.md"}, tool_call_id),
        {"content": "已接受的单次工作完成"},
        {"content": "用户续发完成"},
    ])
    case.control.arm(user_call, "model.response_ready")
    user = await _send(case, session_id, "先处理用户请求")
    saver = case.container.checkpointer

    def sealed(call: str, reader: RolloutCheckpointSaver):
        # 回放屏障停在 transport 返回前；此时已封存，但流尚未提交 ModelCall 记录。
        row, = case.sql(session_id, thread_id,
            "SELECT assembly_id, request_hash FROM context_assemblies WHERE model_call_id=?", (call,))
        assembly = reader.get_context_assembly(session_id, thread_id, assembly_id=row[0])
        assert assembly.request_hash == row[1]
        return assembly

    try:
        await asyncio.to_thread(case.control.acknowledged, user_call, "model.response_ready", 30)
        user_wire = case.request(user_call)
        user_seal = sealed(user_call, saver)
        run = await _check(case, task)
        actual = await _run(case, task, run)
        current = (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]
        assert current["lifecycle"] == "complete" and current["revision"] == task["revision"] + 1
        assert case.call_count(session_id, thread_id) == 1
        assert "task-original-private" not in _wire_text(user_wire["messages"])
        assert_ordinary_dispatch(saver, user_seal, user_wire)
    finally:
        case.control.release(user_call, "model.response_ready")
    await _job(case, user["job_id"])
    await _job(case, (await _run_input(case, actual))["job_id"])
    task_wire = case.request(task_call)
    task_seal = sealed(task_call, saver).to_dict()
    following = await _send(case, session_id, "工具任务完成后再处理这条用户消息")
    await _job(case, following["job_id"])
    following_wire = case.request(following_call)
    system = [message for message in user_wire["messages"] if message["role"] == "system"]
    for wire in (task_wire, case.request(task_result_call), following_wire):
        assert [message for message in wire["messages"] if message["role"] == "system"] == system
        assert wire["tools"] == user_wire["tools"]
    messages = following_wire["messages"]
    assert messages[:len(task_wire["messages"])] == task_wire["messages"]
    task_index, = [index for index, message in enumerate(messages)
                   if "task-original-private" in _wire_text(message.get("content", ""))]
    call_index, = [index for index, message in enumerate(messages)
                   if [call["id"] for call in message.get("tool_calls", [])] == [tool_call_id]]
    result_index, = [index for index, message in enumerate(messages) if message.get("tool_call_id") == tool_call_id]
    answer_index, = [index for index, message in enumerate(messages)
                     if message["role"] == "assistant" and "已接受的单次工作完成" in _wire_text(message.get("content"))]
    following_index, = [index for index, message in enumerate(messages) if message.get("content") == "工具任务完成后再处理这条用户消息"]
    assert task_index < call_index < result_index < answer_index < following_index
    assert messages[task_index]["role"] == "user" and messages[result_index]["role"] == "tool"
    assert not _wire_text(messages[result_index]["content"]).startswith("Error:")
    assert case.call_count(session_id, thread_id) == 4
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        assert sealed(user_call, cold).to_dict() == user_seal.to_dict()
        assert sealed(task_call, cold).to_dict() == task_seal
        assert_ordinary_dispatch(cold, sealed(following_call, cold), following_wire)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("context_mode", ["event", "state"])
@pytest.mark.parametrize("control", ["pause", "terminate"])
async def test_busy_task_queues_without_fake_user_turn_and_cancels_unstarted_work_after_control(
    source_case: RuntimeSourceCase, context_mode: str, control: str,
) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    configuration = _configuration(target, "queue")
    configuration["context"]["mode"] = context_mode
    task = await _create(case, configuration)
    assert task["configuration"]["action"]["target_uri"].startswith(f"backyard://{case.gateway_id}/")
    first_call, next_call = await case.plan(session_id, [
        {"content": "用户工作完成。"}, {"content": "后继用户工作完成。"},
    ])
    case.control.arm(first_call, "model.response_ready")
    case.control.arm_match("task-accepted", "task.action.accepted_before_record", {"task_id": task["task_id"]})
    user = await _send(case, session_id, "先处理用户工作。")
    recorded = False
    try:
        await asyncio.to_thread(case.control.acknowledged, first_call, "model.response_ready", 30)
        run = await _check(case, task)
        barrier = await asyncio.to_thread(case.control.acknowledged_match, "task-accepted")
        changed = await _control(case, task, control)
        expected_lifecycle = "paused" if control == "pause" else "terminated"
        assert changed["lifecycle"] == expected_lifecycle
        assert barrier["details"]["job_id"] is None
        assert case.sql(session_id, thread_id,
            "SELECT job_id,execution_id FROM execution_queue WHERE composer_operation_id=?",
            (barrier["details"]["input_operation_id"],)) == [(None, None)]
        assert case.call_count(session_id, thread_id) == 1
        _release_match(case, "task-accepted")
        recorded = True
        await _run(case, task, run)
        response = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
        assert response.status_code == 200, response.text
        detail = response.json()["data"]
        assert detail["run"]["delivery"]["state"] == "accepted"
        assert detail["consumption"] is None and detail["execution_outcome"] is None
        assert detail["input_receipt"]["disposition"] == "queued"
        successor = await _send(case, session_id, "先跳过已停止的任务，再处理这条消息。")
        queue = (await case.client.get(f"/api/v1/sessions/{session_id}/pending-requests",
                                      params={"thread_id": thread_id})).raise_for_status().json()["data"]
        ordered = (await case.client.put(f"/api/v1/sessions/{session_id}/threads/{thread_id}/pending-requests/order", json={
            "message_ids": [detail["input_receipt"]["message_id"], successor["message_id"]],
            "expected_thread_revision": queue["thread_revision"],
        })).raise_for_status().json()["data"]
        assert [row["message_id"] for row in ordered["requests"]] == [
            detail["input_receipt"]["message_id"], successor["message_id"],
        ]
    finally:
        if not recorded:
            _release_match(case, "task-accepted")
        case.control.release(first_call, "model.response_ready")
    actual = await _run(case, task, run)
    delivery = actual["delivery"]
    assert delivery["state"] == "accepted"
    assert delivery["input_operation_id"] == barrier["details"]["input_operation_id"]
    await _job(case, user["job_id"])
    async with asyncio.timeout(20):
        while (receipt := await _run_input(case, actual, wait_for=None))["disposition"] != "withdrawn":
            await asyncio.sleep(0.02)
    assert receipt["job_id"] is None and receipt["execution_id"] is None and receipt["assembly_id"] is None
    await _composer_job(case, successor)
    assert case.call_count(session_id, thread_id) == 2
    wire_messages = case.request(next_call)["messages"]
    assert sum(message["role"] == "user" and message.get("content") == "先跳过已停止的任务，再处理这条消息。"
               for message in wire_messages) == 1
    successor_receipt = (await case.client.get(
        f"/api/v1/sessions/{session_id}/threads/{thread_id}/message-submissions/{successor['operation_id']}",
    )).raise_for_status().json()["data"]["accepted"]
    assert successor_receipt["turn_id"] is not None and successor_receipt["turn_id"] != user["turn_id"]
    assert case.sql(session_id, thread_id, "SELECT execution_origin,turn_id FROM executions ORDER BY created_at") == [
        ("turn", user["turn_id"]), ("turn", successor_receipt["turn_id"]),
    ]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(0,)]
    assert (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]["lifecycle"] == expected_lifecycle
    case.write_actual("busy-task", {"run": actual, "control": changed, "requests": case.requests()})


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["pause", "edit", "terminate"])
async def test_management_revision_suppresses_unaccepted_action(source_case: RuntimeSourceCase, operation: str) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target))
    case.control.arm_match("task-loaded", "task.run.loaded", {"task_id": task["task_id"]})
    run = await _check(case, task)
    try:
        await asyncio.to_thread(case.control.acknowledged_match, "task-loaded")
        if operation in {"pause", "terminate"}:
            changed = await _control(case, task, operation)
        else:
            configuration = deepcopy(task["configuration"])
            configuration["context"]["content"] = "task-updated-private：新的定义。"
            response = await case.client.put(f"{ROOT}/{task['task_id']}", json={"expected_revision": 1, "configuration": configuration})
            assert response.status_code == 200, response.text
            changed = response.json()["data"]
    finally:
        _release_match(case, "task-loaded")
    actual = await _run(case, task, run, "suppressed")
    assert actual["delivery"] is None
    assert actual["task_revision"] == actual["definition_revision"] == 1
    assert changed["revision"] == 2
    assert await case.container.job_service.list(session_id=session_id) == []
    assert case.call_count(session_id, thread_id) == 0


def _sql(workspace: Path, session_id: str, thread_id: str, statement: str) -> list[tuple]:
    resolver = get_session_path_resolver(workspace / ".bkyd/sessions")
    database = resolver.resolve_thread_node(session_id, thread_id) / "rollout/index.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        return connection.execute(statement).fetchall()


@pytest.mark.asyncio
async def test_mailbox_keeps_one_event_after_backend_dies_before_run_receipt(
    restart_source_case: RestartRuntimeSourceCase,
) -> None:
    case = restart_source_case
    session_id, thread_id, target = await _target(case)
    configuration = _configuration(target, "mailbox")
    configuration["policies"]["completion"] = "after_delivery"
    with_state = deepcopy(configuration)
    with_state["context"]["mode"] = "state"
    invalid = await case.client.post(ROOT, json={"configuration": with_state, "idempotency_key": "state-mailbox"})
    assert invalid.status_code == 422 and "邮箱只接收事件内容" in invalid.text

    task = await _create(case, configuration)
    barrier_id = "mailbox-before-run-receipt"
    case.control.arm_match(barrier_id, "task.action.accepted_before_record", {"task_id": task["task_id"]})
    run = await _check(case, task)
    barrier = await asyncio.to_thread(case.control.acknowledged_match, barrier_id)
    assert barrier["details"]["delivery_state"] == "mailbox_received"
    assert barrier["details"]["job_id"] is None
    assert case.call_count(session_id, thread_id) == 0
    await case.restart(hard=True, while_stopped=lambda: _release_match(case, barrier_id))

    delivered = await _run(case, task, run)
    assert delivered["delivery"]["mailbox_message_id"] == run["run_id"]
    assert delivered["delivery"]["state"] == "mailbox_received"
    assert delivered["delivery"]["job_id"] is None
    current = (await case.client.get(f"{ROOT}/{task['task_id']}")).raise_for_status().json()["data"]
    assert current["lifecycle"] == "complete"
    assert case.call_count(session_id, thread_id) == 0
    collection, reply = await case.plan(session_id, [
        _tool_reply("collect_background_messages", {"timeout_seconds": 1}, "collect-task-mailbox"),
        {"content": "邮箱已读。"},
    ])
    accepted = await _send(case, session_id, "读取已收任务消息。")
    await _job(case, accepted["job_id"])
    assert "task-original-private" not in _wire_text(case.request(collection)["messages"])
    assert _wire_text(case.request(reply)["messages"]).count("task-original-private") == 1
    assert await _run(case, task, run) == delivered
    case.write_actual("task-mailbox-restart", {"barrier": barrier, "run": delivered, "task": current})


@pytest.mark.asyncio
async def test_rollout_maintenance_waits_for_workspace_owner_without_changing_pending_inputs(
    restart_source_case: RestartRuntimeSourceCase,
) -> None:
    case = restart_source_case
    session, thread, _ = await _target(case)
    controls = f"/api/v1/jobs/control?session_id={session}&thread_id={thread}"
    queue = f"/api/v1/sessions/{session}/pending-requests"
    paused = await _post(case, controls, {"action": "pause", "operation_id": uuid4().hex})
    contents = ("维护前的队首输入", "维护前的下一条输入")
    inputs = [await _send(case, session, content) for content in contents]
    expected = [item["message_id"] for item in inputs]

    def maintain(*options: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "configs.maintenance.session_history",
             "--workspace", str(case.workspace), "--rollout-storage", *options],
            capture_output=True, encoding="utf-8", timeout=30, check=False,
        )

    async def pending() -> list[str]:
        response = (await case.client.get(queue, params={"thread_id": thread})).raise_for_status()
        rows = response.json()["data"]["requests"]
        assert all(row["job_id"] is None for row in rows)
        return [row["message_id"] for row in rows]

    preview = await asyncio.to_thread(maintain, "--preview")
    assert preview.returncode == 0, preview.stderr
    assert json.loads(preview.stdout) == {"state": "preview", "databases": [], "traces": []}
    rejected = await asyncio.to_thread(maintain)
    assert rejected.returncode != 0 and "SQLite 状态库已被另一个进程占用" in rejected.stderr
    assert await pending() == expected
    assert case.call_count(session, thread) == 0

    def verify_stopped_owner() -> None:
        stopped = maintain()
        assert stopped.returncode == 0, stopped.stderr
        assert json.loads(stopped.stdout) is None
        assert not (case.workspace / ".bkyd/session-history-migrations").exists()

    await case.restart(hard=True, while_stopped=verify_stopped_owner)
    assert await pending() == expected
    assert case.call_count(session, thread) == 0
    calls = await case.plan(session, [{"content": "第一条已处理"}, {"content": "第二条已处理"}])
    await _post(case, controls, {"action": "resume", "expected_execution_id": None, "expected_pause_id": paused["pause_id"]})
    for accepted in inputs:
        await _composer_job(case, accepted)
    assert case.call_count(session, thread) == 2
    assert [case.request(call)["messages"][-1]["content"] for call in calls] == list(contents)
    case.write_actual("task-workspace-owner-handoff", {
        "preview": json.loads(preview.stdout), "live_write_rejected": rejected.returncode,
        "workspace_pids": [backend.process.pid for backend in case.backends],
        "input_operations": [accepted["operation_id"] for accepted in inputs],
        "message_ids": expected, "requests": case.requests(),
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["context_only", "queue"])
async def test_real_backend_restart_reconciles_accepted_action_before_revision_suppression(
    restart_source_case: RestartRuntimeSourceCase, mode: Literal["context_only", "queue"],
) -> None:
    case = restart_source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target, mode))
    if mode == "queue":
        call, = await case.plan(session_id, [{"content": "重启前接受的任务工作。"}])
    case.control.arm_match("task-before-record", "task.action.accepted_before_record", {"task_id": task["task_id"]})
    run = await _check(case, task)
    barrier = await asyncio.to_thread(case.control.acknowledged_match, "task-before-record")
    if mode == "queue":
        # 先取得实际采用，再改变任务版本。尚未采用的输入另由待发撤回用例覆盖。
        await _job(case, barrier["details"]["job_id"])
    paused = await _control(case, task, "pause")
    configuration = deepcopy(paused["configuration"])
    configuration["context"]["content"] = "task-updated-private：重启后不能重投新正文。"
    response = await case.client.put(f"{ROOT}/{task['task_id']}", json={"expected_revision": paused["revision"], "configuration": configuration})
    assert response.status_code == 200, response.text
    changed = response.json()["data"]
    before = (await case.client.get(f"{ROOT}/{task['task_id']}/runs")).json()["data"]["items"]
    assert len(before) == 1 and before[0]["phase"] == "delivering" and before[0]["delivery"] is None
    await case.restart(hard=True, while_stopped=lambda: _release_match(case, "task-before-record"))
    actual = await _run(case, task, run)
    assert actual["delivery"]["item_id"] == barrier["details"]["item_id"]
    assert actual["delivery"]["state"] == ("saved" if mode == "context_only" else "accepted")
    if mode == "queue":
        assert actual["delivery"]["input_operation_id"] == barrier["details"]["input_operation_id"]
        receipt = await _run_input(case, actual)
        assert receipt["execution_id"] == barrier["details"]["execution_id"]
        assert receipt["job_id"] == barrier["details"]["job_id"]
        assert _wire_text(case.request(call)["messages"]).count("task-original-private") == 1
    else:
        call, = await case.plan(session_id, [{"content": "读取重启后保留的事件。"}])
        accepted = await _send(case, session_id, "读取任务原始事件。")
        await _job(case, accepted["job_id"])
        assert _wire_text(case.request(call)["messages"]).count("task-original-private") == 1
    assert "task-updated-private" not in _wire_text(case.requests())
    current = (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]
    assert (current["lifecycle"], current["revision"], current["definition_revision"]) == ("paused", 3, 2)
    assert current["configuration"] == changed["configuration"]
    assert _sql(case.workspace, session_id, thread_id, "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(0,)]
    assert _sql(case.workspace, session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(1,)]
    assert case.call_count(session_id, thread_id) == 1
    await case.restart(hard=False)
    assert await _run(case, task, run) == actual
    assert case.call_count(session_id, thread_id) == 1
    case.write_actual("task-restart", {"barrier": barrier, "run": actual, "task": current,
                                        "pids": [backend.process.pid for backend in case.backends]})


@pytest.mark.asyncio
async def test_real_http_task_updates_reach_workspace_and_both_changed_session_scopes(
    restart_source_case: RestartRuntimeSourceCase,
) -> None:
    case = restart_source_case
    session_id, _, target = await _target(case)
    other_id, _, other_target = await _target(case)
    task = await _create(case, _configuration(target))

    async def data(lines, event: str) -> dict:
        async with asyncio.timeout(10):
            async for line in lines:
                if line and (frame := json.loads(line)).get("type") == "event":
                    assert frame["event"] == event, frame
                    return frame["data"]
        raise AssertionError(f"任务观察在 {event} 前结束")

    path = ROOT + "/events"
    async with (
        case.client.stream("GET", path) as workspace,
        case.client.stream("GET", path, params={"session_id": session_id}) as previous,
        case.client.stream("GET", path, params={"session_id": other_id}) as following,
    ):
        for response in (workspace, previous, following):
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("application/x-ndjson")
        workspace_lines, previous_lines, following_lines = (response.aiter_lines() for response in (workspace, previous, following))
        assert (await data(workspace_lines, "snapshot"))["items"] == [task]
        assert (await data(previous_lines, "snapshot"))["items"] == [task]
        assert (await data(following_lines, "snapshot"))["items"] == []
        paused = await _control(case, task, "pause")
        for lines in (workspace_lines, previous_lines):
            assert (await data(lines, "changed"))["task"] == paused
        changed = deepcopy(paused["configuration"])
        changed["action"]["target_uri"] = other_target
        response = await case.client.put(f"{ROOT}/{task['task_id']}", json={
            "expected_revision": paused["revision"], "configuration": changed,
        })
        updated = response.raise_for_status().json()["data"]
        assert (await data(workspace_lines, "changed"))["task"] == updated
        removed = await data(previous_lines, "changed")
        assert removed["task_id"] == task["task_id"] and removed.get("task") is None
        assert (await data(following_lines, "changed"))["task"] == updated


@pytest.mark.asyncio
async def test_slow_recovery_does_not_block_start_or_other_tasks_and_respects_pause(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    _session_id, _thread_id, target = await _target(case)
    first = await _create(case, _configuration(target), "first")
    second = await _create(case, _configuration(target), "second")
    runtime = case.container.persistent_task_runtime
    await runtime.stop()
    entered, release = asyncio.Event(), asyncio.Event()
    original = runtime._process_task

    async def slow_recovery(task_id: str) -> None:
        if task_id == first["task_id"]:
            entered.set()
            await release.wait()
        await original(task_id)

    monkeypatch.setattr(runtime, "_process_task", slow_recovery)
    try:
        await asyncio.wait_for(runtime.start(), 1)
        await asyncio.wait_for(entered.wait(), 1)
        response = await case.client.get(f"{ROOT}/{first['task_id']}")
        assert response.json()["data"]["recovering"] is True
        queued = await _check(case, first)
        paused = await _control(case, first, "pause")
        other = await _check(case, second)
        assert (await _run(case, second, other))["delivery"]["state"] == "saved"
        release.set()
        assert (await _run(case, first, queued, "suppressed"))["delivery"] is None
        current = (await case.client.get(f"{ROOT}/{first['task_id']}")).json()["data"]
        assert current["lifecycle"] == paused["lifecycle"] == "paused"
        assert current["revision"] == paused["revision"] and not current["recovering"]
        assert (await case.client.get("/api/v1/health")).status_code == 200
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["initialization", "running"])
async def test_worker_failures_are_visible_and_shutdown_retrieves_the_failure(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    case = source_case
    runtime = case.container.persistent_task_runtime
    await runtime.stop()
    original = runtime.store.list_persistent_tasks

    def broken_store():
        raise RuntimeError("task-storage-fault")

    try:
        if stage == "running":
            await runtime.start()
        monkeypatch.setattr(runtime.store, "list_persistent_tasks", broken_store)
        if stage == "initialization":
            with pytest.raises(RuntimeError, match="task-storage-fault"):
                await runtime.start()
        else:
            runtime._wake.set()
            async with asyncio.timeout(3):
                while runtime._failure is None:
                    await asyncio.sleep(0.01)
        with pytest.raises(RuntimeError, match="后台运行失败（RuntimeError）"):
            runtime.assert_healthy()
        response = await case.client.get("/api/v1/health")
        assert response.status_code == 500, response.text
        assert "后台运行失败（RuntimeError）" in response.text
        assert "task-storage-fault" not in response.text
        monkeypatch.setattr(runtime.store, "list_persistent_tasks", original)
        snapshot = (await case.client.get(ROOT)).json()["data"]
        assert snapshot["runtime"]["state"] == "failed"
        assert "原始诊断日志" in snapshot["runtime"]["error"]
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        with pytest.raises(RuntimeError, match="task-storage-fault"):
            await runtime.stop()
        assert runtime._worker is None and runtime._inflight == {}
    finally:
        monkeypatch.setattr(runtime.store, "list_persistent_tasks", original)
        if runtime._worker is not None:
            with pytest.raises(RuntimeError, match="task-storage-fault"):
                await runtime.stop()
        await runtime.start()


@pytest.mark.asyncio
async def test_slow_goal_recovery_shares_the_worker_and_does_not_block_other_tasks_or_pause(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target), "during-goal-recovery")
    runtime, goals = case.container.persistent_task_runtime, case.container.goal_service
    await runtime.stop()
    goal = await goals.set(session_id, objective="恢复期间暂停后不能迟到续跑")
    entered, release = asyncio.Event(), asyncio.Event()
    original = goals.get

    async def slow_goal(identity: str):
        current = asyncio.current_task()
        if identity == session_id and current is not None and current.get_name() == f"persistent-task:goal:{session_id}":
            entered.set()
            await release.wait()
        return await original(identity)

    monkeypatch.setattr(goals, "get", slow_goal)
    try:
        await asyncio.wait_for(runtime.start(), 1)
        await asyncio.wait_for(entered.wait(), 1)
        management = await case.client.get(f"{ROOT}/{goal.goal_id}")
        assert management.status_code == 200, management.text
        projected = management.json()["data"]
        assert projected["recovering"] and projected["phase"] == "recovering"
        assert projected["goal"]["goal_id"] == goal.goal_id and projected["lifecycle"] == "active"
        # 通用任务继续通过真实 API 发布上下文，不等待慢 Goal 恢复。
        run = await _check(case, task)
        assert (await _run(case, task, run))["delivery"]["state"] == "saved"
        response = await case.client.put(f"/api/v1/sessions/{session_id}/goal", json=await goal_control_payload(case.client, session_id, {"status": "paused"}))
        assert response.status_code == 200, response.text
        paused = response.json()["data"]["goal"]
        assert paused["goal_id"] == goal.goal_id and paused["status"] == "paused"
        projected = (await case.client.get(f"{ROOT}/{goal.goal_id}")).json()["data"]
        assert projected["recovering"] and projected["phase"] == "recovering" and projected["lifecycle"] == "paused"
        release.set()
        async with asyncio.timeout(5):
            while f"goal:{session_id}" in runtime._inflight or runtime._application_work:
                await asyncio.sleep(0.01)
        current = (await case.client.get(f"/api/v1/sessions/{session_id}/goal")).json()["data"]["goal"]
        assert current == paused
        projected = (await case.client.get(f"{ROOT}/{goal.goal_id}")).json()["data"]
        assert not projected["recovering"] and projected["phase"] == "paused" and projected["goal"] == paused
        assert case.call_count(session_id, thread_id) == 0 and case.requests() == []
        assert (await case.client.get("/api/v1/health")).status_code == 200
    finally:
        release.set()



@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_deleted_session_leaves_no_goal_recovery_progress(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id, thread_id, _target_uri = await _target(case)
    runtime, goals = case.container.persistent_task_runtime, case.container.goal_service
    await runtime.stop()
    goal = await goals.set(session_id, objective="恢复期间删除会话")
    entered, release = asyncio.Event(), asyncio.Event()
    original = goals.get

    async def slow_goal(identity: str):
        current = asyncio.current_task()
        if identity == session_id and current is not None and current.get_name() == f"persistent-task:goal:{session_id}":
            entered.set()
            await release.wait()
        return await original(identity)

    monkeypatch.setattr(goals, "get", slow_goal)
    try:
        await runtime.start()
        await asyncio.wait_for(entered.wait(), 1)
        assert runtime.recovering(goal.goal_id)
        # ASGI 装具显式给出受信 Gateway 的 actor；此处不验证 Gateway 鉴权。
        case.client.headers["X-Backyard-Navigation-Actor"] = "user:test-user"
        receipt = await submit_navigation_operation(case.client, "delete_session", target_node_id=session_id,
                                                    wait_for_settlement=True)
        assert receipt["state"] == "committed" and receipt["settlement"] == "settled", receipt
        release.set()
        async with asyncio.timeout(5):
            while f"goal:{session_id}" in runtime._inflight or runtime._application_work:
                await asyncio.sleep(0.01)
        snapshot = (await case.client.get(ROOT)).json()["data"]
        assert snapshot["items"] == []
        assert snapshot["runtime"] == {"state": "running", "recovering_tasks": 0, "error": None}
        assert case.call_count(session_id, thread_id) == 0 and case.requests() == []
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"model_protocol": "responses"}], indirect=True)
async def test_goal_activation_keeps_request_identity_and_completes_through_the_model(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, _target_uri = await _target(case)
    first_call, second_call, third_call = await case.plan(session_id, [
        _tool_reply("manage_task", {"kind": "goal", "action": "get"}, "call_goal_read"),
        _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "call_goal_done"),
        {"content": "目标已经完成"},
    ], thread_id=thread_id)
    response = await case.client.put(f"/api/v1/sessions/{session_id}/goal", json=await goal_control_payload(case.client, session_id, {"objective": "验证目标后调用 manage_task 完成"}))
    assert response.status_code == 200, response.text
    wakeup, = case.sql(session_id, thread_id, "SELECT job_id,request_id,gateway_id FROM runtime_execution_wakeups")
    assert wakeup[1:] == (response.json()["request_id"], case.gateway_id)
    await _job(case, wakeup[0])
    goal = (await case.client.get(f"/api/v1/sessions/{session_id}/goal")).json()["data"]["goal"]
    assert goal["goal_id"] == response.json()["data"]["goal"]["goal_id"] and goal["status"] == "complete"
    goal_turn, = case.sql(session_id, thread_id, "SELECT turn_id FROM turn_acceptances WHERE task_trigger='goal'")
    assert case.sql(session_id, thread_id, "SELECT execution_origin,turn_id,outcome FROM executions") == [("turn", goal_turn[0], "completed")]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(1,)]
    assert case.call_count(session_id, thread_id) == 3 and len(case.requests()) == 3
    system_root = case.request(first_call)["input"][0]
    for call in (first_call, second_call, third_call):
        root, = case.sql(session_id, thread_id,
            "SELECT item.turn_id,item.wire_role,item.execution_id FROM context_assemblies assembly "
            "JOIN context_assembly_selections selected ON selected.assembly_id=assembly.assembly_id "
            "JOIN item_catalog item ON item.item_id=selected.ref_id "
            "WHERE assembly.model_call_id=? AND selected.included=1 AND item.semantic_kind='task_input'", (call,))
        assert root[:2] == (goal_turn[0], "user") and root[2]
        native = case.request(call)["input"]
        assert native[0] == system_root and system_root["role"] == "system"
        sources = [
            (entry["role"], block)
            for entry in native if entry.get("role") in {"system", "user"}
            for part in entry["content"] if part.get("text", "").startswith("<context_sources ")
            for block in parse_source_blocks(part["text"])
            if block.source_identity == "instruction:persistent-tasks"
        ]
        (role, policy), = sources
        assert role == "system" and policy.root_placement == "root_eligible"
        task_position, = [index for index, entry in enumerate(native)
                          if "本轮由任务运行时启动" in _wire_text(entry)]
        assert native[task_position]["role"] == root[1]
        # 工具回执可以复述目标，不计为状态来源的重复投影。
        state, = [entry for entry in native if "untrusted_objective" in _wire_text(entry.get("content", []))]
        assert _wire_text(state).count("验证目标后调用 manage_task 完成") == 1
        expected_tools = {
            first_call: [], second_call: ["call_goal_read"], third_call: ["call_goal_read", "call_goal_done"],
        }[call]
        tool_entries = [(index, entry["type"], entry["call_id"]) for index, entry in enumerate(native)
                        if entry.get("type") in {"function_call", "function_call_output"}]
        assert all(task_position < index for index, _, _ in tool_entries)
        assert [(kind, call_id) for _, kind, call_id in tool_entries] == [
            (kind, call_id) for call_id in expected_tools for kind in ("function_call", "function_call_output")
        ]
    # 显式验证 worker 排空，而不是把测试函数结束误记为生命周期完成。
    await asyncio.wait_for(case.container.persistent_task_runtime.stop(), 5)
    assert case.container.persistent_task_runtime._worker is None


async def test_persistent_task_policy_retires_legacy_goal_prompt_at_toolset_boundary(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session, thread, _ = await _target(case)
    instruction = agent_factory.InstructionProducerSpec
    policy_keys = tool_set_producer.build_toolset_policy_keys
    old_id = "instruction:goal-control"
    source_id = "instruction:persistent-tasks"

    def legacy_instruction(**kwargs):
        # 在建图收集本批来源身份前切换旧声明，仍由真实注册和控制事务核验归属。
        spec = instruction(**kwargs)
        if spec.source_id == source_id:
            revision = sha256_jcs({"content": spec.content})
            spec = replace(spec, source_id=old_id, source_kind="goal_control_policy", name="Goal 控制规则",
                           root_placement="tail_only", policy_key=None, revision=revision,
                           update_binding=replace(spec.update_binding, publication_revision=revision))
        return spec

    def policy_frames(call, identity=source_id):
        return [
            (message["role"], block)
            for message in case.request(call)["messages"]
            if message["role"] in {"system", "user"} and message["content"].startswith("<context_sources ")
            for block in parse_source_blocks(message["content"])
            if block.source_identity == identity
        ]

    def assembly(call):
        (assembly_id,), = case.sql(session, thread, "SELECT assembly_id FROM context_assemblies WHERE model_call_id=?", (call,))
        return case.container.checkpointer.get_context_assembly(session, thread, assembly_id=assembly_id)

    with monkeypatch.context() as old_release:
        old_release.setattr(agent_factory, "InstructionProducerSpec", legacy_instruction)
        old_release.setattr(tool_set_producer, "build_toolset_policy_keys", lambda names, **_: policy_keys(names))
        old_call, = await case.plan(session, [{"content": "旧版正常结束"}], thread_id=thread)
        await _job(case, (await _send(case, session, "旧版用户消息"))["job_id"])
    (role, old_policy), = policy_frames(old_call, old_id)
    assert role == "user" and old_policy.root_placement == "tail_only"
    old_seal = assembly(old_call).to_dict()
    await case.container.agent_execution_service._residency_tracker.close(session_id=session)

    original_body = old_policy.body
    updated_body = original_body + "\nR12 软件规则更新验收。"
    for index, (prompt, body) in enumerate((
        ("换版后的用户正文", original_body), ("同一前缀继续", original_body), ("规则升级后续发", updated_body),
    )):
        if index == 2:
            await case.container.agent_execution_service._residency_tracker.close(session_id=session)
            monkeypatch.setattr(agent_factory, "PERSISTENT_TASK_SYSTEM_PROMPT", body)
        call, = await case.plan(session, [{"content": "新版正常结束"}], thread_id=thread)
        await _job(case, (await _send(case, session, prompt))["job_id"])
        (role, policy), = policy_frames(call)
        assert not policy_frames(call, old_id)
        assert role == "system" and policy.root_placement == "root_eligible"
        assert policy.body == body
        messages = case.request(call)["messages"]
        assert messages[-1] == {"role": "user", "content": prompt}
        assert case.request(old_call)["tools"] == case.request(call)["tools"]
        binding = assembly(call).seal_binding
        assert binding.prefix.state.epoch.reason == EpochReason.TOOLSET_CHANGED
        if index == 0:
            new_root = messages[0]
            new_epoch = binding.prefix.state.epoch
        elif index == 1:
            assert messages[0] == new_root and binding.prefix.state.epoch == new_epoch
        else:
            assert binding.prefix.state.epoch.ordinal == new_epoch.ordinal + 1
    assert assembly(old_call).to_dict() == old_seal


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"model_protocol": "responses", "managed_gateway": True}], indirect=True)
async def test_goal_slot_is_read_once_until_created_during_tool_batch(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session, thread, _ = await _target(case)
    database = case.container.workspace_activity_service.store
    connect = database.connection
    reads: list[str] = []
    store = case.container.persistent_task_runtime.store
    load_control = Mock(wraps=store.goal_model_state)
    build_message = Mock(wraps=goal_context.goal_state_message)
    monkeypatch.setattr(store, "goal_model_state", load_control)
    monkeypatch.setattr(goal_context, "goal_state_message", build_message)

    def track(statement: str) -> None:
        if "FROM persistent_tasks t" in statement and "t.application_type='goal'" in statement and session in statement:
            reads.append(statement)

    def traced_connection() -> sqlite3.Connection:
        connection = connect()
        connection.set_trace_callback(track)
        return connection

    monkeypatch.setattr(database, "connection", traced_connection)
    name = "goal-slot-fixed.txt"
    content = "goal-slot-checked-content"
    (case.workspace / name).write_text(content, encoding="utf-8")
    calls = await case.plan(session, [
        *(_tool_reply("read_file", {"path": name}, f"goal-slot-{index}") for index in range(6)),
        {"content": "已完成核对。"},
    ], thread_id=thread)
    barrier = f"{calls[3]}:tool-call:goal-slot-3"
    phase = "canonical.tool_result.before_commit"
    case.control.arm(barrier, phase)
    objective = "在工具运行期间新增的暂停目标"
    try:
        job = await _send(case, session, "连续检查工作区说明。")
        await asyncio.to_thread(case.control.acknowledged, barrier, phase, 20)
        before = len(reads)
        created = await case.client.put(f"/api/v1/sessions/{session}/goal", json=await goal_control_payload(
            case.client, session, {"objective": objective, "status": "paused"},
        ))
        created.raise_for_status()
        after_control = len(reads)
    finally:
        case.control.release(barrier, phase)
    await _job(case, job["job_id"])
    case.write_actual("goal-slot", {"calls": calls, "reads": reads, "before": before,
                                   "control_loads": load_control.call_count, "message_builds": build_message.call_count,
                                   "after_control": after_control, "requests": case.requests()})
    for index, call in enumerate(calls[1:]):
        output, = [
            item["output"] for item in case.request(call)["input"]
            if item.get("type") == "function_call_output" and item["call_id"] == f"goal-slot-{index}"
        ]
        assert content in output
    assert all(objective not in _wire_text(case.request(call)["input"]) for call in calls[:4])
    assert all(objective in _wire_text(case.request(call)["input"]) for call in calls[4:])
    # JOB_STARTED 的归属和控制写入各自核对，模型准备每个稳定区间只查一次。
    assert sum("control_origin" in sql for sql in reads[:before]) == 1
    assert sum("control_origin" in sql for sql in reads[after_control:]) == 1
    assert load_control.call_count == 2
    build_message.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"model_protocol": "responses"}], indirect=True)
async def test_goal_edit_during_tool_batch_only_updates_the_next_request(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, _ = await _target(case)
    goal_path = f"/api/v1/sessions/{session_id}/goal"
    old, new, latest = "核对旧页面的内容", "改为核对新的验收文件", "最后以工作区说明为准"
    batch = _tool_reply("read_file", {"path": "README.md"}, "goal-edit-read")
    batch["tool_calls"].append(_tool_reply("manage_task", {"kind": "goal", "action": "get"}, "goal-edit-get")["tool_calls"][0])
    first, following, closing, final = await case.plan(session_id, [
        batch,
        _tool_reply("manage_task", {"kind": "goal", "action": "pause"}, "goal-edit-old-pause"),
        _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "goal-edit-complete"),
        {"content": "新的目标已完成"},
    ], thread_id=thread_id)
    # 第一批真实模型工具已派发，冻结其历史请求，然后提交用户编辑。
    barrier = f"{first}:tool-call:goal-edit-read"
    tool_phase, model_phase = "canonical.tool_result.before_commit", "model.response_ready"
    case.control.arm(barrier, tool_phase)
    case.control.arm(following, model_phase)
    try:
        created = await case.client.put(goal_path, json=await goal_control_payload(case.client, session_id, {"objective": old}))
        created.raise_for_status()
        await asyncio.to_thread(case.control.acknowledged, barrier, tool_phase, 20)
        original = case.request(first)
        sealed, = case.sql(session_id, thread_id, "SELECT request_hash,snapshot_json FROM context_assemblies WHERE model_call_id=?", (first,))
        assert old in _wire_text(original["input"]) and new not in _wire_text(original["input"])
        edited = await case.client.put(goal_path, json=await goal_control_payload(case.client, session_id, {"objective": new}))
        edited.raise_for_status()
        assert case.call_count(session_id, thread_id) == 1
        case.control.release(barrier, tool_phase)
        await asyncio.to_thread(case.control.acknowledged, following, model_phase, 20)
        follow = case.request(following)["input"]
        assert {entry["call_id"] for entry in follow if entry.get("type") == "function_call_output"} == {
            "goal-edit-read", "goal-edit-get",
        }
        assert new in _wire_text(follow)
        # 模型已经观察新版本；给出暂停工具前再次编辑，旧请求不得修改新版本。
        edited = await case.client.put(goal_path, json=await goal_control_payload(case.client, session_id, {"objective": latest}))
        edited.raise_for_status()
        case.control.release(following, model_phase)
        wakeup, = case.sql(session_id, thread_id, "SELECT job_id,execution_id FROM runtime_execution_wakeups")
        await _job(case, wakeup[0])
        assert case.request(first) == original
        assert case.sql(session_id, thread_id, "SELECT request_hash,snapshot_json FROM context_assemblies WHERE model_call_id=?", (first,)) == [sealed]
        close_wire = case.request(closing)["input"]
        old_pause, = [entry["output"] for entry in close_wire if entry.get("call_id") == "goal-edit-old-pause" and entry.get("type") == "function_call_output"]
        assert "旧模型请求不能修改它" in old_pause
        assert latest in _wire_text(close_wire) and latest in _wire_text(case.request(final)["input"])
        goal = (await case.client.get(goal_path)).json()["data"]["goal"]
        assert goal["goal_id"] == created.json()["data"]["goal"]["goal_id"]
        assert goal["objective"] == latest and goal["status"] == "complete"
        await asyncio.wait_for(case.container.persistent_task_runtime.stop(), 5)
        assert case.sql(session_id, thread_id, "SELECT job_id,execution_id FROM runtime_execution_wakeups") == [wakeup]
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(1,)]
        case.write_actual("goal-inflight-edit", {"state": goal, "wakeup": wakeup, "requests": case.requests()})
    finally:
        case.control.release(barrier, tool_phase)
        case.control.release(following, model_phase)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"model_protocol": "responses"}], indirect=True)
@pytest.mark.parametrize("tool_batch", [False, True], ids=["terminal", "inflight"])
async def test_goal_budget_only_closes_the_original_turn(
    source_case: RuntimeSourceCase, tool_batch: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id, thread_id, _ = await _target(case)
    store = case.container.persistent_task_runtime.store
    accounting = Mock(wraps=store.goal_job_accounting)
    monkeypatch.setattr(store, "goal_job_accounting", accounting)
    publish = case.container.job_event_bus.publish
    started_reads: list[tuple[str, int]] = []

    async def observe_start(**event):
        if event["event_type"] != EventType.JOB_STARTED:
            return await publish(**event)
        # 只统计启动归属，排除工具读取、用量结算和后续状态观察。
        with monkeypatch.context() as scope:
            read = Mock(wraps=store.goal_read)
            scope.setattr(store, "goal_read", read)
            result = await publish(**event)
            started_reads.append((result.job_id, read.call_count))
            return result

    monkeypatch.setattr(case.container.job_event_bus, "publish", observe_start)
    terminal = {"content": "只报告已完成的工作。"}
    if tool_batch:
        call = _tool_reply("manage_task", {"kind": "goal", "action": "get"}, "goal-budget-get")
        replies = [call, terminal]
    else:
        replies = [terminal]
    calls = await case.plan(session_id, replies, thread_id=thread_id,
                            usage={"input_tokens": 7, "output_tokens": 4, "total_tokens": 11})
    if tool_batch:
        case.control.arm(calls[1], "model.response_ready")
    goal_path = f"/api/v1/sessions/{session_id}/goal"
    start = await case.client.put(goal_path, json=await goal_control_payload(case.client, session_id, {
        "objective": "验证预算在原执行内部结算", "token_budget": 10,
    }))
    assert start.status_code == 200, start.text
    try:
        if tool_batch:
            await asyncio.to_thread(case.control.acknowledged, calls[1], "model.response_ready", 20)
            state = (await case.client.get(goal_path)).json()["data"]["goal"]
            assert state["status"] == "budget_limited" and state["tokens_used"] == 11
            wrap = case.request(calls[1])
            assert not wrap.get("tools")
            assert "预算已耗尽" in _wire_text(wrap["input"])
            assert len([item for item in wrap["input"] if item.get("type") == "function_call_output"]) == 1
            case.control.release(calls[1], "model.response_ready")
        wakeup, = case.sql(session_id, thread_id, "SELECT job_id,execution_id FROM runtime_execution_wakeups")
        await _job(case, wakeup[0])
        async with asyncio.timeout(10):
            while True:
                state = (await case.client.get(goal_path)).json()["data"]["goal"]
                if state["tokens_used"] == len(calls) * 11:
                    break
                await asyncio.sleep(0.05)
        assert state["status"] == "budget_limited"
        await asyncio.wait_for(case.container.persistent_task_runtime.stop(), 5)
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(1,)]
        assert case.sql(session_id, thread_id, "SELECT job_id,execution_id FROM runtime_execution_wakeups") == [wakeup]
        assert case.call_count(session_id, thread_id) == len(calls)
        assert [call.args for call in accounting.call_args_list] == [(state["goal_id"], wakeup[0])] * len(calls)
        case.write_actual(f"goal-budget-{tool_batch}", {"state": state, "wakeup": wakeup, "requests": case.requests(),
                                                        "started_reads": started_reads,
                                                        "accounting_reads": accounting.call_count})
        assert started_reads == [(wakeup[0], 1)]
    finally:
        if tool_batch:
            case.control.release(calls[1], "model.response_ready")


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [
    {"model_protocol": "responses", "fallback_protocol": "chat_completions"},
], indirect=True)
async def test_persistent_task_root_survives_cross_protocol_fallback(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target, "queue"))
    primary, backup = await case.plan(session_id, [{"content": "从备用协议完成任务"}],
                                      thread_id=thread_id, first_attempt_failure=503)
    run = await _run(case, task, await _check(case, task))
    await _job(case, (await _run_input(case, run))["job_id"])
    first, = [entry for entry in case.request(primary)["input"] if "task-original-private" in _wire_text(entry)]
    second, = [entry for entry in case.request(backup)["messages"] if "task-original-private" in _wire_text(entry)]
    assert first["role"] == second["role"] == "user"
    selected = case.sql(session_id, thread_id,
        "SELECT m.model_call_id,m.execution_id,m.attempt,sel.ref_id FROM model_calls m "
        "JOIN context_assembly_selections sel ON sel.assembly_id=m.assembly_id "
        "JOIN item_catalog item ON item.item_id=sel.ref_id "
        "WHERE sel.included=1 AND item.semantic_kind='task_input' ORDER BY m.attempt")
    assert len(selected) == 2
    assert [row[0] for row in selected] == [primary, backup]
    assert selected[0][1] == selected[1][1] and selected[0][3] == selected[1][3]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(1,)]
    case.write_actual("task-root-fallback", {"selected": selected, "requests": case.requests()})


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"model_protocol": "responses"}], indirect=True)
async def test_missing_native_task_body_does_not_dispatch(source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.infrastructure.rollout_context.provider import native_request

    case = source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target, "queue"))
    project = native_request.project_runtime_notice_content

    def lose_body(payload):
        content = project(payload)
        return "" if "task-original-private" in _wire_text(content) else content

    monkeypatch.setattr(native_request, "project_runtime_notice_content", lose_body)
    run = await _run(case, task, await _check(case, task))
    job = await _job(case, (await _run_input(case, run))["job_id"], "failed")
    assert "native task_input 缺少模型正文" in job["error_message"]
    endpoint = f"{ROOT}/{task['task_id']}/runs/{run['run_id']}"
    response = await case.client.get(endpoint)
    assert response.status_code == 200, response.text
    detail = response.json()["data"]
    assert detail["execution_outcome"] == "failed" and detail["consumption"] is None
    assert "task-original-private" in detail["action_content"]

    store = case.container.persistent_task_service._store
    read_run = store.run

    def mismatched_execution(task_id: str, run_id: str):
        original = read_run(task_id, run_id)
        return original.model_copy(update={"delivery": original.delivery.model_copy(update={"input_operation_id": "other"})})

    with monkeypatch.context() as fault:
        fault.setattr(store, "run", mismatched_execution)
        rejected = await case.client.get(endpoint)
        assert rejected.status_code == 500 and "任务投递回执与原 Run 输入身份不一致" in rejected.json()["message"]
        assert rejected.headers["X-Request-ID"] == rejected.json()["request_id"]

    # 删除末条投递会破坏提交边界，详情入口必须报告损坏且不补造正文。
    item_id = f"item-{detail['input_receipt']['message_id']}"
    index = case.container.checkpointer._storage.storage.root(session_id, thread_id=thread_id) / "index.sqlite"
    with sqlite3.connect(index) as connection:
        connection.execute("DELETE FROM item_catalog WHERE item_id = ?", (item_id,))
    missing = await case.client.get(endpoint)
    assert missing.status_code == 500 and "database_meta 与 item catalog 末尾边界不一致" in missing.json()["message"]
    assert missing.headers["X-Request-ID"] == missing.json()["request_id"]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM item_catalog WHERE item_id = ?", (item_id,)) == [(0,)]
    assert case.requests() == []


async def test_model_manages_the_same_goal_as_the_session_api(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, _ = await _target(case)
    path = f"/api/v1/sessions/{session_id}/goal"
    catalog = await case.client.get("/api/v1/tools")
    assert catalog.status_code == 200, catalog.text
    names = {tool["tool_id"] for tool in catalog.json()["data"]}
    assert "manage_task" in names
    assert not names.intersection({"get_goal", "create_goal", "update_goal", "manage_goal"})
    created = await case.client.put(path, json=await goal_control_payload(case.client, session_id, {
        "objective": "原始任务", "status": "paused", "token_budget": 2000,
    }))
    assert created.status_code == 200, created.text
    original = created.json()["data"]["goal"]
    revision = original["control_revision"]
    actions = [
        ("edit", revision, {"goal": {"objective": "更新任务", "token_budget": None}}),
        ("resume", revision, {}),
        ("resume", revision + 1, {}),
        ("delete", revision + 2, {}),
    ]
    calls = await case.plan(session_id, [
        _tool_reply("manage_task", {"kind": "goal", "action": "get"}, "call_goal_before_manage"),
        *(_tool_reply("manage_task", {
            "kind": "goal", "action": action, "expected_revision": version, **arguments,
        }, f"call_goal_manage_{index}") for index, (action, version, arguments) in enumerate(actions)),
        {"content": "目标已清除。"},
    ], thread_id=thread_id)
    job = (await _send(case, session_id, "更新目标内容，取消预算上限，继续后清除。"))["job_id"]
    await _job(case, job)

    assert any(tool["function"]["name"] == "manage_task" for tool in case.request(calls[0])["tools"])
    edited = case.tool_result(f"{calls[1]}:tool-call:call_goal_manage_0")["goal"]
    resumed = case.tool_result(f"{calls[3]}:tool-call:call_goal_manage_2")["goal"]
    assert edited["goal_id"] == resumed["goal_id"] == original["goal_id"]
    assert (edited["objective"], edited["status"], edited["token_budget"]) == ("更新任务", "paused", None)
    assert "Goal 控制版本冲突" in _wire_text(case.request(calls[3])["messages"])
    assert resumed["status"] == "active"
    cleared = case.tool_result(f"{calls[4]}:tool-call:call_goal_manage_3")
    assert cleared["status"] == "applied" and cleared["goal"] is None
    receipt = await case.client.get(f"{path}-operations/{cleared['operation_id']}")
    assert receipt.status_code == 200 and receipt.json()["data"] == cleared
    assert (await case.client.get(path)).json()["data"]["goal"] is None


async def test_model_manages_only_persistent_task_targeting_its_thread(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, thread_id, target = await _target(case)
    _, _, other_target = await _target(case)
    foreign = await _create(case, _configuration(other_target), "foreign-target")
    task = await _create(case, _configuration(target), "current-target")
    config = {**_configuration(target), "name": "已更新的持久任务"}
    calls = await case.plan(session_id, [
        _tool_reply("manage_task", {"kind": "persistent_task", "action": "list"}, "call_task_list"),
        _tool_reply("manage_task", {
            "kind": "persistent_task", "action": "delete", "task_id": foreign["task_id"],
            "expected_revision": foreign["revision"],
        }, "call_task_foreign"),
        _tool_reply("manage_task", {
            "kind": "persistent_task", "action": "edit", "task_id": task["task_id"],
            "expected_revision": task["revision"], "configuration": config,
        }, "call_task_edit"),
        _tool_reply("manage_task", {
            "kind": "persistent_task", "action": "create", "configuration": {
                **_configuration(target), "name": "由模型创建的持久任务",
            },
        }, "call_task_create"),
        {"content": "已更新本 Thread 的持久任务。"},
    ], thread_id=thread_id)
    job = (await _send(case, session_id, "更新本线程的持久任务名称。"))["job_id"]
    await _job(case, job)
    listed = case.tool_result(f"{calls[0]}:tool-call:call_task_list")
    assert listed["thread_uri"] == target
    assert [item["task_id"] for item in listed["tasks"]] == [task["task_id"]]
    assert "动作目标不属于当前 Thread" in _wire_text(case.request(calls[2])["messages"])
    assert (await case.client.get(f"{ROOT}/{foreign['task_id']}")).json()["data"]["lifecycle"] == "active"
    assert (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]["configuration"]["name"] == config["name"]
    created = case.tool_result(f"{calls[3]}:tool-call:call_task_create")
    assert (await case.client.get(f"{ROOT}/{created['task_id']}")).json()["data"]["configuration"]["name"] == "由模型创建的持久任务"


@pytest.mark.asyncio
async def test_session_archival_serializes_with_messages_and_persistent_task(restart_source_case: RestartRuntimeSourceCase) -> None:

    from httpx import Request

    from app.gateway.credentials import load_or_create_gateway_id
    from tests.support.api_helpers import with_message_run_operation_id
    from tests.support.session_navigation.http_operations import (
        enqueue_navigation_operation,
        wait_for_navigation_operation,
    )

    case = restart_source_case
    gateway_id = load_or_create_gateway_id(case.artifacts_dir / "archive-gateway-id.json")
    session_id, thread_id, target = await _target(case)
    root = f"/api/v1/sessions/{session_id}"
    selection_path = f"{root}/threads/{thread_id}/selection"

    async def session_revision() -> int:
        response = await case.client.get(selection_path)
        assert response.status_code == 200, response.text
        return response.json()["data"]["session_node_revision"]

    async def enqueue_archival(kind: str, revision: int | None = None, *, operation: str | None = None) -> str:
        snapshot = await case.client.get("/api/v1/session-catalog/snapshot")
        assert snapshot.status_code == 200, snapshot.text
        operation = operation or f"op_{uuid4().hex}"
        response = await case.client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
            "client_operation_id": operation, "client_sequence": 1, "kind": kind,
            "base_catalog_revision": snapshot.json()["data"]["catalog_revision"],
            "target_node_id": session_id, "expected_revision": await session_revision() if revision is None else revision,
        }]})
        assert response.status_code == 202, response.text
        return operation

    async def bind_navigation_actor(request: Request) -> None:
        # 仅导航模拟代理身份。模型回放继续使用装具的独立后端来源。
        if request.url.path.startswith("/api/v1/session-catalog/operations"):
            request.headers.update({"X-Backyard-Gateway-Id": gateway_id, "X-Backyard-Navigation-Actor": "user:archive-test"})

    case.client.event_hooks["request"].append(bind_navigation_actor)

    async def assert_resource_admission(code: str) -> None:
        for path, data in (
            ("/resources/terminals", {}),
            ("/resources/browsers", {"thread_id": thread_id}),
            ("/debug/node/action", {"thread_id": thread_id, "action": "stop"}),
        ):
            response = await case.client.post(f"/api/v1{path}", json={"session_id": session_id, **data})
            assert response.status_code == 409 and response.json()["detail"]["code"] == code, response.text

    folder = await submit_navigation_operation(
        case.client, "create_folder", name="归档会话的子目录", parent_node_id=session_id,
    )
    assert folder["state"] == "committed"
    configuration = _configuration(target)
    configuration["trigger"].update(type_id="builtin.interval", interval_seconds=3600)
    task = await _create(case, configuration)
    call, = await case.plan(session_id, [{"content": "archive-before"}])
    workspace_id = (await case.client.get("/api/v1/workspace")).json()["data"]["workspace_id"]
    case.control.arm(call, "model.response_ready")
    message = with_message_run_operation_id({"message": {"content": "archive-message"}, "run": {"mode": "single_agent", "agent_id": "default"}})
    active_revision = await session_revision()
    operation = f"op_{uuid4().hex}"
    admitted_phase = "archive.stop.admitted"
    stopped_phase = "navigation.archive.stopped"
    case.control.arm(session_id, admitted_phase)
    case.control.arm(operation, stopped_phase)
    try:
        accepted = await _post(case, f"{root}/messages", message)
        await asyncio.to_thread(case.control.acknowledged, call, "model.response_ready")
        queued = await _send(case, session_id, "archive-queued")
        assert (queued["disposition"], queued["job_id"], queued["turn_id"]) == ("queued", None, None)
        execution = (await case.client.get(f"/api/v1/jobs/control?session_id={session_id}&thread_id={thread_id}")).json()["data"]
        assert execution["execution_id"]
        await enqueue_archival("archive_session", active_revision, operation=operation)
        await asyncio.to_thread(case.control.acknowledged, session_id, admitted_phase)
        await assert_resource_admission("archive_in_progress")
        for params in ({}, {"thread_id": thread_id}):
            snapshot = await case.client.get(f"{root}/pending-requests", params=params)
            assert snapshot.status_code == 200, snapshot.text
            assert [(item["message_id"], item["job_id"]) for item in snapshot.json()["data"]["requests"]] == [
                (queued["message_id"], None),
            ]
        repeated = await _post(case, f"{root}/messages", message)
        assert repeated["job_id"] == accepted["job_id"]
        competing = with_message_run_operation_id({"message": {"content": "archiving-race"}, "run": {"mode": "single_agent", "agent_id": "default"}})
        rejected = await case.client.post(f"{root}/messages", json=competing)
        assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "archive_in_progress", rejected.text
        steer = await case.client.post(f"{root}/threads/{thread_id}/messages", json={
            "operation_id": f"op_{uuid4().hex}", "message": {"content": "归档期间的引导"},
            "run": {"delivery": "start_or_steer_turn"},
        })
        assert steer.status_code == 409 and steer.json()["detail"]["code"] == "archive_in_progress", steer.text
        address = {"gateway_id": gateway_id, "workspace_id": workspace_id, "session_id": session_id, "thread_id": thread_id}
        remote = await case.client.post(f"{root}/inter-agent-messages", headers={
            "X-Backyard-Gateway-Id": gateway_id, "X-Backyard-Communication-Origin": gateway_id,
        }, json={"communication_id": f"comm_{uuid4().hex}", "source": address, "target": address,
                 "payload": {"content": "延迟到达的通信"}, "request_id": "req_archive_communication"})
        assert remote.status_code == 409 and remote.json()["detail"]["code"] == "archive_in_progress", remote.text
        case.control.release(session_id, admitted_phase)
        await asyncio.to_thread(case.control.acknowledged, operation, stopped_phase)
        dependent = await enqueue_navigation_operation(
            case.client, "create_folder", name="等待原归档的目录", parent_node_id=folder["created_node_id"],
        )
        independent = await submit_navigation_operation(case.client, "create_folder", name="独立的导航操作")
        assert independent["state"] == "committed"
        waiting = await case.client.get("/api/v1/session-catalog/operations", params={"operation_id": dependent})
        assert waiting.json()["data"]["items"][0]["state"] == "queued", waiting.text
        pending = (await case.client.get(selection_path)).json()["data"]
        assert pending["session_archive_operation"]["operation_id"] == operation
        assert pending["session_archive_operation"]["state"] == "running"
        assert pending["session_archived_at"] is None
        rejected = await case.client.post(f"{root}/messages", json=competing)
        assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "archive_in_progress", rejected.text
    finally:
        case.control.release(session_id, admitted_phase)
        case.control.release(call, "model.response_ready")
    await _job(case, accepted["job_id"], "cancelled")
    await case.restart(hard=True, while_stopped=lambda: case.control.release(operation, stopped_phase))
    archived = await wait_for_navigation_operation(case.client, operation)
    assert archived["state"] == "committed", archived
    await assert_resource_admission("session_archived")
    assert (await wait_for_navigation_operation(case.client, dependent))["state"] == "committed"
    control_path = f"/api/v1/jobs/control?session_id={session_id}&thread_id={thread_id}"
    control = (await case.client.get(control_path)).json()["data"]
    assert control["state"] == "paused", control
    paused = (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]
    assert paused["lifecycle"] == "paused"
    assert (await case.client.get(root)).json()["data"]["archived_at"]
    active_list = (await case.client.get("/api/v1/sessions")).json()["data"]["items"]
    assert session_id not in {item["session_id"] for item in active_list}
    archived_list = (await case.client.get("/api/v1/session-catalog/archived")).json()["data"]["items"]
    assert session_id in {item["node_id"] for item in archived_list}
    repeated = await _post(case, f"{root}/messages", message)
    assert repeated["job_id"] == accepted["job_id"]
    next_message = with_message_run_operation_id({"message": {"content": "archive-after"}, "run": {"mode": "single_agent", "agent_id": "default"}})
    rejected = await case.client.post(f"{root}/messages", json=next_message)
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "session_archived", rejected.text
    blocked_resume = await case.client.post(control_path, json={
        "action": "resume", "expected_execution_id": control["execution_id"], "expected_pause_id": control["pause_id"],
    })
    assert blocked_resume.status_code == 409
    queue_path = f"{root}/pending-requests"
    pending = (await case.client.get(queue_path, params={"thread_id": thread_id})).json()["data"]
    waiting, = pending["requests"]
    assert waiting["message_id"] == queued["message_id"] and waiting["job_id"] is None
    for response in (
        await case.client.post(f"{root}/threads/{thread_id}/pending-requests/withdraw", json={
            "message_ids": [waiting["message_id"]],
        }),
        await case.client.delete(f"{queue_path}/{waiting['message_id']}"),
        await case.client.post(f"{root}/stop"),
    ):
        assert response.status_code == 409 and response.json()["detail"]["code"] == "session_archived", response.text
    assert (await case.client.get(queue_path, params={"thread_id": thread_id})).json()["data"]["requests"] == [waiting]
    resume = await case.client.post(f"{ROOT}/{paused['task_id']}/control", json={"expected_revision": paused["revision"], "action": "resume"})
    assert resume.status_code == 409 and resume.json()["detail"]["code"] == "session_archived", resume.text
    stale = await wait_for_navigation_operation(case.client, await enqueue_archival("restore_session", active_revision))
    assert stale["state"] == "rejected", stale
    await case.restart(hard=False)
    rejected = await case.client.post(f"{root}/messages", json=next_message)
    assert rejected.status_code == 409 and case.call_count(session_id, thread_id) == 1, rejected.text
    restarted_control = (await case.client.get(control_path)).json()["data"]
    assert restarted_control["state"] == "paused", restarted_control
    restored = await wait_for_navigation_operation(case.client, await enqueue_archival("restore_session"))
    assert restored["state"] == "committed", restored
    await case.plan(session_id, [{"content": "archive-queued-preserved"}, {"content": "archive-restored"}])
    sent = await _post(case, f"{root}/messages", next_message)
    assert (sent["disposition"], sent["job_id"], sent["turn_id"]) == ("queued", None, None)
    assert (await case.client.get(control_path)).json()["data"]["state"] == "paused"
    assert case.call_count(session_id, thread_id) == 1
    await _post(case, control_path, {
        "action": "resume", "expected_execution_id": restarted_control["execution_id"],
        "expected_pause_id": restarted_control["pause_id"],
    })
    await _job(case, (await wait_for_opened_message(case.client, queued))["job_id"])
    await _job(case, (await wait_for_opened_message(case.client, sent))["job_id"])
    assert case.call_count(session_id, thread_id) == 3
