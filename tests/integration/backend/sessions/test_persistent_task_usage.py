"""通过真实任务、模型与恢复入口验证通用计量，不预填任务执行状态。"""

import asyncio
import json
from dataclasses import asdict

import pytest

from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
)
from app.core.identifier import create_prefixed_id
from app.core.resource_uri import thread_resource_uri
from tests.integration.backend.sessions.test_persistent_task_models import (
    _answer,
    _begin,
    _model_configuration,
)
from tests.integration.backend.sessions.test_persistent_tasks import (
    ROOT,
    _check,
    _configuration,
    _create,
    _release_match,
    _run,
    _run_input,
    _target,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RestartRuntimeSourceCase,
    RuntimeSourceCase,
    _job,
    _tool_reply,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    restart_source_case as restart_source_case,  # noqa: PLC0414 - 沿当前文件隔离
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 沿当前文件隔离
)

USAGE = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}


async def _usage(case, task_id: str, tokens: int) -> dict:
    async with asyncio.timeout(15):
        while True:
            response = await case.client.get(f"{ROOT}/{task_id}")
            assert response.status_code == 200, response.text
            state = response.json()["data"]
            if state["tokens_used"] == tokens:
                return state
            assert state["tokens_used"] < tokens, state
            await asyncio.sleep(0.02)


async def test_unlimited_tool_loop_usage_and_execution_identity_survive_restart(restart_source_case: RestartRuntimeSourceCase):
    case = restart_source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target, "queue"))
    assert task["configuration"]["token_budget"] is None
    await case.plan(session_id, [_tool_reply("manage_task", {"kind": "goal", "action": "get"}, "call_usage_goal"), {"content": "已完成本次任务"}], usage=USAGE)
    run = await _check(case, task, "first-run")
    accepted = await _run(case, task, run)
    await _job(case, (await _run_input(case, accepted))["job_id"])
    metered = await _usage(case, task["task_id"], 20)
    assert metered["revision"] == task["revision"] and metered["lifecycle"] == "active"
    assert metered["sync_version"] > task["sync_version"]
    await case.restart(hard=True)
    restored = await _usage(case, task["task_id"], 20)
    assert restored["revision"] == task["revision"]
    assert await _check(case, task, "first-run") == accepted
    assert case.call_count(session_id, thread_id) == 2
    # 产品会对空回复进行一次重试；两次真实调用都必须入账。
    await case.plan(session_id, [{"content": ""}, {"content": "空回复重试后完成"}], usage=USAGE)
    second = await _run(case, task, await _check(case, task, "second-run"))
    await _job(case, (await _run_input(case, second))["job_id"])
    final = await _usage(case, task["task_id"], 40)
    assert final["lifecycle"] == "active" and final["revision"] == task["revision"]
    assert (await _run_input(case, second))["job_id"] != (await _run_input(case, accepted))["job_id"]
    assert case.call_count(session_id, thread_id) == 4
    case.write_actual("task-usage-restart", {"before": metered, "restored": restored, "final": final})


async def test_model_check_spends_task_budget_and_suppresses_work(source_case: RuntimeSourceCase):
    case = source_case
    judge_id, judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    configuration = _model_configuration(work_uri, judge_uri)
    configuration["token_budget"] = 10
    task = await _create(case, configuration)
    run = await _begin(case, task, "judge-budget")
    await case.plan(judge_id, [{"content": json.dumps(_answer(run))}], usage=USAGE)
    _release_match(case, "judge-budget")
    actual = await _run(case, task, run, "suppressed")
    state = await _usage(case, task["task_id"], 10)
    assert state["lifecycle"] == "needs_attention" and "预算" in state["reason"]
    assert actual["evaluation"] is not None and actual["delivery"] is None
    assert case.call_count(judge_id, judge_thread) == 1
    assert case.call_count(work_id, work_thread) == 0
    response = await case.client.post(f"{ROOT}/{task['task_id']}/control", json={
        "expected_revision": state["revision"], "action": "resume",
    })
    assert response.status_code == 409 and "预算" in response.text


async def test_cancelled_execution_keeps_usage_from_the_completed_tool_call(source_case: RuntimeSourceCase):
    case = source_case
    session_id, thread_id, target = await _target(case)
    task = await _create(case, _configuration(target, "queue"))
    calls = await case.plan(session_id, [
        _tool_reply("manage_task", {"kind": "goal", "action": "get"}, "call_cancel_usage"), {"content": "中断后不应接受的回复"},
    ], usage=USAGE)
    case.control.arm(calls[1], "model.response_ready")
    run = await _run(case, task, await _check(case, task, "cancel-usage"))
    try:
        await asyncio.to_thread(case.control.acknowledged, calls[1], "model.response_ready", 20)
        response = await case.client.post(f"/api/v1/sessions/{session_id}/interrupt")
        assert response.status_code == 200, response.text
    finally:
        case.control.release(calls[1], "model.response_ready")
    await _job(case, (await _run_input(case, run))["job_id"], "cancelled")
    state = await _usage(case, task["task_id"], 10)
    assert state["lifecycle"] == "active" and case.call_count(session_id, thread_id) == 2


async def test_thread_delete_settles_accepted_action_and_retries_original_accounting(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id, _, sibling_target = await _target(case)
    sessions = case.container.session_service
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id) as owner:
        creation = await owner.create(
            idempotency_key="task-target-for-deletion", session_id=session_id, thread_id=None, delegation_id=None,
            initial_state="idle", session_metadata={
                "graph_binding": asdict(DEEP_AGENT_GRAPH_BINDING),
                "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                "task_seed": None, "task_reference": None,
            }, artifact_manifest={},
        )
    child = creation.child_thread_id
    path = sessions.path_resolver.resolve_thread_node(session_id, child)
    task = await _create(case, _configuration(thread_resource_uri(sessions.workspace_id, session_id, child), "queue"))
    unrelated = await _create(case, _configuration(sibling_target), "unrelated")
    await case.plan(session_id, [{"content": "已完成原任务"}], thread_id=child, usage=USAGE)
    barrier_id = "task-before-delete"
    case.control.arm_match(barrier_id, "task.action.accepted_before_record", {"task_id": task["task_id"]})
    try:
        run = await _check(case, task)
        barrier = await asyncio.to_thread(case.control.acknowledged_match, barrier_id)
        identity = barrier["details"]
        await _job(case, identity["job_id"])
        original = case.container.checkpointer.execution_progress

        def unavailable(session_id, thread_id, **kwargs):
            if thread_id == child:
                raise OSError("原任务执行用量暂不可读")
            return original(session_id, thread_id, **kwargs)

        monkeypatch.setattr(case.container.checkpointer, "execution_progress", unavailable)
        selection = await sessions.thread_selection(session_id, child)
        operation = create_prefixed_id("op")
        route = f"/api/v1/sessions/{session_id}/threads/{child}/deletion"
        headers = {"X-Backyard-Gateway-Id": "gateway_789f146c159aa74461af8dacca7341ca",
                   "X-Backyard-Navigation-Actor": "user:test-user"}
        request = {"operation_id": operation, "expected_session_node_revision": selection.session_node_revision,
                   "expected_thread_catalog_revision": selection.thread_catalog_revision}

        async def receipt(*, failed: bool) -> dict:
            async with asyncio.timeout(10):
                while True:
                    response = await case.client.get(route, headers=headers, params={"operation_id": operation})
                    result = response.raise_for_status().json()["data"]
                    if result["error_code"] is not None or result["state"] == "completed":
                        assert (result["error_code"] == "cleanup_failed") == failed, result
                        return result
                    await asyncio.sleep(0.02)

        (await case.client.put(route, headers=headers, json=request)).raise_for_status()
        blocked = await receipt(failed=True)
        assert "原任务执行用量暂不可读" in blocked["error_detail"] and path.is_dir()
        delivered = await _run(case, task, run)
        assert delivered["delivery"]["input_operation_id"] == identity["input_operation_id"]
        assert (await _run(case, unrelated, await _check(case, unrelated)))["delivery"]["state"] == "saved"

        monkeypatch.setattr(case.container.checkpointer, "execution_progress", original)
        retried = (await case.client.put(route, headers=headers, json=request)).raise_for_status().json()["data"]
        assert retried["operation_id"] == operation
        async with asyncio.timeout(10):
            while True:
                response = await case.client.get(route, headers=headers, params={"operation_id": operation})
                finished = response.raise_for_status().json()["data"]
                if finished["receipt_revision"] > blocked["receipt_revision"]:
                    assert finished["state"] == "completed" and finished["error_code"] is None, finished
                    break
                await asyncio.sleep(0.02)
        assert not path.exists()
        assert (await _usage(case, task["task_id"], 10))["lifecycle"] == "paused"
    finally:
        _release_match(case, barrier_id)

    assert await _run(case, task, run) == delivered
    detail = (await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")).raise_for_status().json()["data"]
    assert detail["execution_outcome"] == "completed" and detail["action_content"] is None
    assert case.call_count(session_id, child) == 1
    state = (await case.client.get(ROOT)).raise_for_status().json()["data"]
    assert state["runtime"]["state"] == "running"


async def test_thread_delete_settles_mailbox_receipt_before_reclaim(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id, _, _ = await _target(case)
    sessions = case.container.session_service
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id) as owner:
        creation = await owner.create(
            idempotency_key="task-mailbox-target-for-deletion", session_id=session_id, thread_id=None, delegation_id=None,
            initial_state="idle", session_metadata={
                "graph_binding": asdict(DEEP_AGENT_GRAPH_BINDING),
                "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                "task_seed": None, "task_reference": None,
            }, artifact_manifest={},
        )
    child = creation.child_thread_id
    path = sessions.path_resolver.resolve_thread_node(session_id, child)
    task = await _create(case, _configuration(thread_resource_uri(sessions.workspace_id, session_id, child), "mailbox"))
    barrier_id = "mailbox-task-before-delete"
    case.control.arm_match(barrier_id, "task.action.accepted_before_record", {"task_id": task["task_id"]})
    try:
        run = await _check(case, task)
        barrier = await asyncio.to_thread(case.control.acknowledged_match, barrier_id)
        assert barrier["details"]["delivery_state"] == "mailbox_received"
        assert barrier["details"]["job_id"] is None
        selection = await sessions.thread_selection(session_id, child)
        operation = create_prefixed_id("op")
        route = f"/api/v1/sessions/{session_id}/threads/{child}/deletion"
        headers = {"X-Backyard-Gateway-Id": "gateway_789f146c159aa74461af8dacca7341ca",
                   "X-Backyard-Navigation-Actor": "user:test-user"}
        request = {"operation_id": operation, "expected_session_node_revision": selection.session_node_revision,
                   "expected_thread_catalog_revision": selection.thread_catalog_revision}
        (await case.client.put(route, headers=headers, json=request)).raise_for_status()
        async with asyncio.timeout(10):
            while True:
                response = await case.client.get(route, headers=headers, params={"operation_id": operation})
                deletion = response.raise_for_status().json()["data"]
                assert deletion["error_code"] is None, deletion
                if deletion["state"] == "completed":
                    break
                await asyncio.sleep(.05)
        assert not path.exists()
        delivered = await _run(case, task, run)
        assert delivered["delivery"]["mailbox_message_id"] == run["run_id"]
        assert delivered["delivery"]["state"] == "mailbox_received"
        assert case.call_count(session_id, child) == 0
        case.write_actual("task-mailbox-deletion-receipt", {"deletion": deletion, "run": delivered})
    finally:
        _release_match(case, barrier_id)


async def test_invalid_model_decision_still_accounts_the_completed_call(source_case: RuntimeSourceCase):
    case = source_case
    judge_id, _judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    task = await _create(case, _model_configuration(work_uri, judge_uri))
    run = await _begin(case, task, "invalid-judgment")
    await case.plan(judge_id, [{"content": "不是合法的判断 JSON"}], usage=USAGE)
    _release_match(case, "invalid-judgment")
    actual = await _run(case, task, run, "failed")
    state = await _usage(case, task["task_id"], 10)
    assert actual["delivery"] is None and state["lifecycle"] == "needs_attention"
    assert case.call_count(work_id, work_thread) == 0
