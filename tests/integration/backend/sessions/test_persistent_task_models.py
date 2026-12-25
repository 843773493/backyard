"""模型判断使用真实任务/执行准入和canonical结果，覆盖迟到、隔离与硬重启。"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import pytest

from tests.integration.backend.sessions.test_persistent_tasks import (
    ROOT,
    _check,
    _configuration,
    _control,
    _create,
    _release_match,
    _run,
    _run_input,
    _target,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    ModelReplayCase,
    RestartRuntimeSourceCase,
    RuntimeSourceCase,
    _job,
    _send,
    _tool_reply,
    _wire_text,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    restart_source_case as restart_source_case,  # noqa: PLC0414 - 当前文件独立工作区
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 当前文件独立工作区
)


def _model_configuration(target: str, judge: str) -> dict:
    configuration = _configuration(target, "queue")
    configuration["condition"] = {"version": "1", "type_id": "builtin.model", "script": None, "rule": None,
                                  "model": {"thread_uri": judge, "instruction": "根据本次输入判断是否继续。"}}
    return configuration


def _answer(run: dict, decision: str = "proceed") -> dict:
    return {"run_id": run["run_id"], "definition_revision": run["definition_revision"],
            "decision": decision, "reason": f"本次判断-{decision}", "result": {"evaluated": run["trigger_key"]}}


async def _begin(case: ModelReplayCase, task: dict, key: str, *, check_only: bool = False) -> dict:
    case.control.arm_match(key, "task.check.started_before_launch", {"task_id": task["task_id"]})
    run = await _check(case, task, key, check_only=check_only)
    await asyncio.to_thread(case.control.acknowledged_match, key)
    return run


async def _evaluation(case: ModelReplayCase, task: dict, run: dict) -> dict:
    async with asyncio.timeout(30):
        while True:
            response = await case.client.get(f"{ROOT}/{task['task_id']}/runs")
            assert response.status_code == 200, response.text
            actual, = [row for row in response.json()["data"]["items"] if row["run_id"] == run["run_id"]]
            if actual["evaluation"] is not None:
                return actual["evaluation"]
            await asyncio.sleep(0.02)


async def _derived_receipt(case: ModelReplayCase, session_id: str, thread_id: str, derived_task_id: str, *,
                           status: str = "completed", wait_seconds: int = 20) -> dict:
    response = await case.client.get(f"/api/v1/derived-executions/{derived_task_id}",
        params={"session_id": session_id, "thread_id": thread_id, "wait_seconds": wait_seconds})
    assert response.status_code == 200, response.text
    receipt = response.json()["data"]
    assert receipt["status"] == status, receipt
    return receipt


@pytest.mark.asyncio
async def test_all_model_decisions_use_explicit_execution_and_only_proceed_runs_work(source_case: RuntimeSourceCase) -> None:
    case = source_case
    judge_id, judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    log_path = f"/api/v1/sessions/{judge_id}/llm-request-logs"
    lookup_path = f"/api/v1/sessions/{judge_id}/threads/{judge_thread}/llm-request-logs/by-model-call"
    old_call = None
    for decision in ["wait", "proceed", "complete", "needs_attention"]:
        task = await _create(case, _model_configuration(work_uri, judge_uri), decision)
        run = await _begin(case, task, decision)
        answer = _answer(run, decision)
        judge_call, = await case.plan(judge_id, [{"content": json.dumps(answer)}])
        work_calls = await case.plan(work_id, [{"content": "只处理通过的工作。"}]) if decision == "proceed" else []
        _release_match(case, decision)
        actual = await _run(case, task, run, "delivered" if decision == "proceed" else "checked")
        assert actual["decision"] == {key: answer[key] for key in ["decision", "reason", "result"]}
        evaluation = actual["evaluation"]
        assert evaluation["thread_uri"] == judge_uri
        assert all(evaluation.get(name) is None for name in ("source_item_id", "job_id", "execution_id"))
        derived = await _derived_receipt(case, judge_id, judge_thread, evaluation["derived_task_id"])
        assert derived["source_last_ref"] is None
        handle = case.container.background_task_registry.get_handle(judge_id, evaluation["derived_task_id"])
        assert handle.metadata["request_context"]["request_id"] == run["request_id"]
        assert await case.container.job_service.list(session_id=judge_id) == []
        checkpoint = case.container.checkpointer
        assert checkpoint.derived_execution_reference(judge_id, thread_id=judge_thread,
            execution_id=derived["result"]["execution_id"]).task_id == evaluation["derived_task_id"]
        request = _wire_text(case.request(judge_call))
        assert run["run_id"] in request and task["configuration"]["context"]["content"] in request
        assert "只返回一个JSON对象" in request
        assert actual["request_id"] == run["request_id"]
        current = (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]
        assert current["lifecycle"] == (decision if decision in {"complete", "needs_attention"} else "active")
        if decision == "proceed":
            await _job(case, (await _run_input(case, actual))["job_id"])
            assert run["run_id"] in _wire_text(case.request(work_calls[0]))
        else:
            assert actual["delivery"] is None
        response = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
        assert response.status_code == 200, response.text
        detail = response.json()["data"]
        assert detail["evaluation_target"] == {"session_id": judge_id, "thread_id": judge_thread, "uri": evaluation["thread_uri"]}
        assert detail["work_target"]["session_id"] == work_id and detail["work_target"]["thread_id"] == work_thread
        assert detail["check_input"]["run_id"] == run["run_id"]
        assert (detail["consumption"] is not None) == (decision == "proceed")
        match = (await case.client.get(f"{lookup_path}/{judge_call}")).raise_for_status().json()["data"]
        log = (await case.client.get(f"{log_path}/{match['reference']['file_name']}")).raise_for_status().json()["data"]
        assert log["request"]["task_type"] == "persistent_task_check"
        if old_call is not None:
            assert (await case.client.get(f"{lookup_path}/{old_call}")).status_code == 404
        old_call = judge_call
    assert case.call_count(work_id, work_thread) == 1 and case.call_count(judge_id, judge_thread) == 4
    prior = None
    for index in range(2):
        call, = await case.plan(judge_id, [{"content": f"通用派生回复 {index}"}])
        receipt = (await case.client.post("/api/v1/derived-executions", json={
            "session_id": judge_id, "thread_id": judge_thread, "idempotency_key": f"log-generic-{index}",
            "instruction": "请给出独立结论", "max_model_calls": 1, "timeout_seconds": 30,
        })).raise_for_status().json()["data"]
        await _derived_receipt(case, judge_id, judge_thread, receipt["task_id"])
        match = (await case.client.get(f"{lookup_path}/{call}")).raise_for_status().json()["data"]
        log = (await case.client.get(f"{log_path}/{match['reference']['file_name']}")).raise_for_status().json()["data"]
        assert log["request"]["task_type"] == "generic_derived"
        if prior is not None:
            assert (await case.client.get(f"{lookup_path}/{prior}")).status_code == 404
        prior = call
    assert (await case.client.get(f"{lookup_path}/{old_call}")).status_code == 200


@pytest.mark.asyncio
async def test_model_invalid_or_unrelated_responses_never_reuse_previous_valid_reply(source_case: RuntimeSourceCase) -> None:
    case = source_case
    judge_id, judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    await case.plan(judge_id, [{"content": json.dumps({"run_id": "ptrun_previous", "definition_revision": 1,
        "decision": "proceed", "reason": "旧执行的有效判断", "result": {}})}])
    previous = await _send(case, judge_id, "生成另一执行的历史回复。")
    await _job(case, previous["job_id"])
    for index in range(5):
        task = await _create(case, _model_configuration(work_uri, judge_uri), f"invalid-{index}")
        run = await _begin(case, task, f"invalid-{index}")
        answer = _answer(run)
        if index == 0:
            content = "这不是JSON。"
        elif index == 1:
            answer["run_id"] = "ptrun_previous"
            content = json.dumps(answer)
        elif index == 2:
            answer["definition_revision"] += 1
            content = json.dumps(answer)
        elif index == 3:
            answer["decision"] = "maybe"
            content = json.dumps(answer)
        else:
            answer["reason"] = ""
            content = json.dumps(answer)
        await case.plan(judge_id, [{"content": content}])
        _release_match(case, f"invalid-{index}")
        actual = await _run(case, task, run, "failed")
        assert actual["decision"] is None and actual["delivery"] is None and actual["evaluation"] is not None
        assert "模型" in actual["error"]
        current = (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]
        assert current["lifecycle"] == "needs_attention"
    assert case.call_count(work_id, work_thread) == 0 and case.call_count(judge_id, judge_thread) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_busy_judge_serializes_checks_and_uses_only_final_model_output(source_case: RuntimeSourceCase) -> None:
    case = source_case
    judge_id, judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    task = await _create(case, _model_configuration(work_uri, judge_uri))
    busy_call, = await case.plan(judge_id, [{"content": "先完成独立的已有工作。"}])
    case.control.arm(busy_call, "model.response_ready")
    busy = await _send(case, judge_id, "先占用判断Thread。")
    await asyncio.to_thread(case.control.acknowledged, busy_call, "model.response_ready", 30)
    run = await _begin(case, task, "queued-first")
    second = await _check(case, task, "queued-second")
    (case.workspace / "model-condition.txt").write_text("真正的检查材料", encoding="utf-8")
    intermediate = _tool_reply("read_file", {"path": "model-condition.txt"}, "check-read")
    intermediate["content"] = "这段中间说明不是最终判断。"
    _, final_call = await case.plan(judge_id, [intermediate, {"content": json.dumps(_answer(run, "wait"))}])
    case.control.arm(final_call, "model.response_ready")
    _release_match(case, "queued-first")
    evaluation = await _evaluation(case, task, run)
    try:
        await asyncio.to_thread(case.control.acknowledged, final_call, "model.response_ready", 30)
        await _derived_receipt(case, judge_id, judge_thread, evaluation["derived_task_id"], status="running", wait_seconds=0)
        assert [job.job_id for job in await case.container.job_service.list(session_id=judge_id)] == [busy["job_id"]]
        await case.container.persistent_task_runtime.stop()
        await case.container.persistent_task_runtime.start()
        case.control.arm_match("second-launch", "task.check.started_before_launch", {"task_id": task["task_id"]})
        await case.plan(judge_id, [{"content": json.dumps(_answer(second, "wait"))}])
        case.control.release(final_call, "model.response_ready")
        actual = await _run(case, task, run, "checked")
        await asyncio.to_thread(case.control.acknowledged_match, "second-launch")
        assert actual["decision"]["decision"] == "wait" and actual["evaluation"] == evaluation
        assert "真正的检查材料" in _wire_text(case.request(final_call))
    finally:
        _release_match(case, "second-launch")
        case.control.release(busy_call, "model.response_ready")
    await _job(case, busy["job_id"])
    following = await _run(case, task, second, "checked")
    assert following["evaluation"]["derived_task_id"] != evaluation["derived_task_id"]
    assert case.call_count(judge_id, judge_thread) == 4 and case.call_count(work_id, work_thread) == 0

    invalid = await _begin(case, task, "intermediate-decision")
    intermediate["content"] = json.dumps(_answer(invalid, "proceed"))
    await case.plan(judge_id, [intermediate, {"content": "没有给出最终判断。"}])
    _release_match(case, "intermediate-decision")
    failed = await _run(case, task, invalid, "failed")
    assert failed["decision"] is None and failed["delivery"] is None
    assert case.call_count(judge_id, judge_thread) == 6 and case.call_count(work_id, work_thread) == 0


@pytest.mark.asyncio
async def test_judge_isolation_and_late_dry_run_preserve_management_revision(source_case: RuntimeSourceCase) -> None:
    case = source_case
    judge_id, judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    invalid = _model_configuration(work_uri, work_uri)
    response = await case.client.post(ROOT, json={"idempotency_key": "same-action", "configuration": invalid})
    assert response.status_code == 422, response.text
    invalid = _model_configuration(work_uri, judge_uri)
    invalid["trigger"].update(type_id="builtin.execution_end", source_uri=judge_uri)
    response = await case.client.post(ROOT, json={"idempotency_key": "same-source", "configuration": invalid})
    assert response.status_code == 422, response.text
    task = await _create(case, _model_configuration(work_uri, judge_uri))
    for operation in ["pause", "edit", "trial", "terminate"]:
        if operation == "trial":
            task = await _control(case, task, "pause")
        run = await _begin(case, task, operation, check_only=operation == "trial")
        call, = await case.plan(judge_id, [{"content": json.dumps(_answer(run, "complete" if operation == "trial" else "proceed"))}])
        case.control.arm(call, "model.response_ready")
        _release_match(case, operation)
        await asyncio.to_thread(case.control.acknowledged, call, "model.response_ready", 30)
        if operation == "edit":
            configuration = deepcopy(task["configuration"])
            configuration["context"]["content"] = "新的上下文不能替换已经冻结的检查。"
            response = await asyncio.wait_for(case.client.put(f"{ROOT}/{task['task_id']}", json={
                "expected_revision": task["revision"], "configuration": configuration,
            }), 1)
            assert response.status_code == 200, response.text
            changed = response.json()["data"]
        elif operation in {"pause", "terminate"}:
            changed = await asyncio.wait_for(_control(case, task, operation), 1)
        else:
            changed = task
        case.control.release(call, "model.response_ready")
        actual = await _run(case, task, run, "checked" if operation == "trial" else "suppressed")
        assert actual["decision"]["result"]["evaluated"] == operation and actual["delivery"] is None
        current = (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]
        assert current["revision"] == changed["revision"] and current["lifecycle"] == changed["lifecycle"]
        task = await _control(case, current, "resume") if operation != "terminate" else current
    assert case.call_count(judge_id, judge_thread) == 4 and case.call_count(work_id, work_thread) == 0
    assert task["lifecycle"] == "terminated"
    response = await case.client.post(f"{ROOT}/{task['task_id']}/control", json={
        "expected_revision": task["revision"], "action": "resume",
    })
    assert response.status_code == 409, response.text
    response = await case.client.post(f"{ROOT}/{task['task_id']}/checks", json={
        "expected_revision": task["revision"], "idempotency_key": "after-termination", "check_only": True,
    })
    assert response.status_code == 409, response.text
    assert (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"] == task


@pytest.mark.asyncio
async def test_cancelled_model_check_is_failure_without_work_or_other_task_damage(source_case: RuntimeSourceCase) -> None:
    case = source_case
    judge_id, judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    task = await _create(case, _model_configuration(work_uri, judge_uri))
    run = await _begin(case, task, "cancel-check")
    case.control.arm_match("cancel-runtime", "task.check.before_derived_start", {"task_id": task["task_id"]})
    _release_match(case, "cancel-check")
    await asyncio.to_thread(case.control.acknowledged_match, "cancel-runtime")
    evaluation = await _evaluation(case, task, run)
    derived_id = evaluation["derived_task_id"]
    response = await case.client.post(f"/api/v1/derived-executions/{derived_id}/cancel",
                                      json={"session_id": judge_id, "thread_id": judge_thread})
    assert response.status_code == 200, response.text
    _release_match(case, "cancel-runtime")
    await _derived_receipt(case, judge_id, judge_thread, derived_id, status="cancelled")
    actual = await _run(case, task, run, "failed")
    assert actual["decision"] is None and actual["delivery"] is None and "未成功" in actual["error"]
    revoked = await _create(case, _model_configuration(work_uri, judge_uri), "revoked-task")
    run = await _begin(case, revoked, "revoke-check")
    case.control.arm_match("revoke-runtime", "task.check.before_derived_start", {"task_id": revoked["task_id"]})
    _release_match(case, "revoke-check")
    await asyncio.to_thread(case.control.acknowledged_match, "revoke-runtime")
    try:
        await _control(case, revoked, "pause")
    finally:
        _release_match(case, "revoke-runtime")
    actual = await _run(case, revoked, run, "suppressed")
    assert actual["decision"] is None and actual["delivery"] is None
    healthy = await _create(case, _configuration(work_uri), "independent-task")
    assert (await _run(case, healthy, await _check(case, healthy)))["delivery"]["state"] == "saved"
    assert case.call_count(judge_id, judge_thread) == case.call_count(work_id, work_thread) == 0


@pytest.mark.asyncio
async def test_model_acceptance_hard_restart_reuses_original_result_and_execution(restart_source_case: RestartRuntimeSourceCase) -> None:
    case = restart_source_case
    judge_id, judge_thread, judge_uri = await _target(case)
    work_id, work_thread, work_uri = await _target(case)
    task = await _create(case, _model_configuration(work_uri, judge_uri))
    run = await _begin(case, task, "model-restart")
    judge_call, = await case.plan(judge_id, [{"content": json.dumps(_answer(run))}])
    work_call, = await case.plan(work_id, [{"content": "重启后处理原判断。"}])
    case.control.arm_match("accepted", "task.check.model_accepted_before_record", {"task_id": task["task_id"]})
    _release_match(case, "model-restart")
    barrier = await asyncio.to_thread(case.control.acknowledged_match, "accepted")
    derived_id = barrier["details"]["derived_task_id"]
    completed = await _derived_receipt(case, judge_id, judge_thread, derived_id)
    assert "task-original-private" in _wire_text(case.request(judge_call))
    await case.restart(hard=True, while_stopped=lambda: _release_match(case, "accepted"))
    actual = await _run(case, task, run)
    assert actual["evaluation"]["derived_task_id"] == derived_id
    assert await _derived_receipt(case, judge_id, judge_thread, derived_id) == completed
    assert actual["request_id"] == run["request_id"] and actual["definition_revision"] == run["definition_revision"]
    await _job(case, (await _run_input(case, actual))["job_id"])
    assert run["run_id"] in _wire_text(case.request(work_call))
    await case.restart(hard=True)
    assert await _run(case, task, run) == actual
    assert case.call_count(judge_id, judge_thread) == 1 and case.call_count(work_id, work_thread) == 1
