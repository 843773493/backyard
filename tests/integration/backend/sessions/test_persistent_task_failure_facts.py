"""持久任务的失败由真实准入生成并保留可诊断的位置及原归属。"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3

import pytest

from app.abstractions.job_executor import JobRuntimeStateProtocol
from app.core.exceptions import NotFoundError
from app.services.business.job.service import JobService
from tests.integration.backend.sessions.test_persistent_task_execution_events import (
    _event_configuration,
    _event_runs,
)
from tests.integration.backend.sessions.test_persistent_task_generations import (
    generation_configuration,
    generation_state,
)
from tests.integration.backend.sessions.test_persistent_task_models import (
    _answer,
    _begin,
    _derived_receipt,
    _model_configuration,
)
from tests.integration.backend.sessions.test_persistent_tasks import (
    ROOT,
    _check,
    _configuration,
    _control,
    _create,
    _release_match,
    _run,
    _target,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 沿当前文件隔离工作区。
)


@pytest.mark.parametrize("stage", [
    "delivery-reconcile", "context-admission", "execution-admission",
    "model-check-reconcile", "model-check-admission",
])
async def test_failed_admission_preserves_native_diagnostics_in_task_errors(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, stage: str,
) -> None:
    case = source_case
    session_id, _thread_id, target = await _target(case)
    judge_id, _judge_thread, judge = await _target(case)
    configuration = (_model_configuration(target, judge) if stage.startswith("model-") else
                     _configuration(target, "context_and_run" if stage == "execution-admission" else "context_only"))
    if stage.startswith("model-"):
        configuration["action"]["delivery_mode"] = "context_only"
    task = await _create(case, configuration)
    runtime = case.container.persistent_task_runtime
    private_paths = ("/private/task-store.sqlite", r"C:\private\task-store.sqlite", r"\\target\private\task-store.sqlite")
    raw_detail = "原始准入失败: " + " | ".join(private_paths)
    raw_error = NotFoundError({"native_location": raw_detail}) if stage.endswith("reconcile") else ValueError(raw_detail)

    def fail_read(*_args: object, **_kwargs: object) -> None:
        raise raw_error

    async def fail_admission(*_args: object, **_kwargs: object) -> None:
        raise raw_error

    with monkeypatch.context() as fault, caplog.at_level(logging.ERROR):
        if stage == "delivery-reconcile":
            fault.setattr(runtime._dispatcher, "context_published", fail_read)
        elif stage == "model-check-reconcile":
            fault.setattr(runtime._derived, "find_evaluation", fail_admission)
        elif stage == "model-check-admission":
            fault.setattr(runtime._derived, "submit", fail_admission)
        else:
            method = "publish_runtime_context" if stage == "context-admission" else "submit_runtime_event"
            fault.setattr(runtime._orchestrator, method, fail_admission)
        run = await _check(case, task)
        failed = await _run(case, task, run, "failed")

    current_response = await case.client.get(f"{ROOT}/{task['task_id']}")
    assert current_response.status_code == 200, current_response.text
    assert current_response.headers["X-Request-ID"] == current_response.json()["request_id"]
    current = current_response.json()["data"]
    assert current["lifecycle"] == "needs_attention" and current["reason"] == failed["error"]
    assert failed["delivery"] is None and failed["evaluation"] is None
    assert failed["request_id"] == run["request_id"] and failed["run_id"] == run["run_id"]
    assert f"stage={stage}" in failed["error"]
    assert f"error={type(raw_error).__name__}" in failed["error"]
    assert task["task_id"] in failed["error"] and run["run_id"] in failed["error"]
    assert (judge if stage.startswith("model-") else target) in failed["error"]
    detail_response = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
    assert detail_response.status_code == 200, detail_response.text
    assert detail_response.headers["X-Request-ID"] == detail_response.json()["request_id"]
    assert private_paths[0] in failed["error"]
    assert detail_response.json()["data"]["run"]["error"] == failed["error"]
    with sqlite3.connect((case.workspace / ".boxteam/state/workspace.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT error FROM persistent_task_runs WHERE run_id=?", (run["run_id"],)).fetchone() == (failed["error"],)
        assert connection.execute("SELECT reason FROM persistent_tasks WHERE task_id=?", (task["task_id"],)).fetchone() == (failed["error"],)
    assert any(record.name == "app.core.failures" and f"{type(raw_error).__name__}:" in record.getMessage()
               and private_paths[0] in record.getMessage() for record in caplog.records)
    assert private_paths[0] in caplog.text and "task-store.sqlite" in caplog.text
    assert case.requests() == []

    # 修复后由原管理入口恢复并建立新运行；原失败记录及其身份不得被重写。
    resumed = await _control(case, current, "resume")
    if stage.startswith("model-"):
        retried = await _begin(case, resumed, "retry")
        await case.plan(judge_id, [{"content": json.dumps(_answer(retried))}])
        _release_match(case, "retry")
    else:
        if stage == "execution-admission":
            await case.plan(session_id, [{"content": "原任务已通过正式入口恢复。"}])
        retried = await _check(case, resumed, "retry")
    delivered = await _run(case, resumed, retried)
    assert delivered["run_id"] != failed["run_id"] and delivered["error"] is None
    assert await _check(case, resumed, "retry") == delivered
    if stage == "execution-admission":
        await _job(case, delivered["delivery"]["job_id"])
    original = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
    assert original.json()["data"]["run"] == failed
    case.write_actual(f"task-failure-{stage}", {"failed": failed, "current": current, "recovered": delivered})


async def test_execution_source_failure_preserves_committed_history_and_resumes_at_explicit_cursor(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    case = source_case
    session_id, thread_id, source = await _target(case)
    _target_id, _target_thread, target = await _target(case)
    task = await _create(case, _event_configuration(source, target))
    saver = case.container.checkpointer
    raw_error = NotFoundError({"native_location": "/private/completion-store.sqlite"})
    original_completions = saver.execution_completions

    def fail_completion(session_id: str, thread_id: str, *, after_commit_id: int | None):
        page = original_completions(session_id, thread_id, after_commit_id=after_commit_id)
        if page.records:
            raise raw_error
        return page

    with monkeypatch.context() as fault, caplog.at_level(logging.ERROR):
        fault.setattr(saver, "execution_completions", fail_completion)
        await case.plan(session_id, [{"content": "来源执行已经真实完成。"}])
        accepted = await _send(case, session_id, "完成来源工作。")
        accepted_job_id = accepted["job_id"]
        assert isinstance(accepted_job_id, str)
        await _job(case, accepted_job_id)
        async with asyncio.timeout(5):
            while True:
                response = await case.client.get(f"{ROOT}/{task['task_id']}")
                assert response.status_code == 200, response.text
                current = response.json()["data"]
                if current["lifecycle"] == "needs_attention":
                    break
                await asyncio.sleep(0.02)

    reason = current["reason"]
    assert "stage=execution-source" in reason and "error=NotFoundError" in reason
    assert task["task_id"] in reason and source in reason and "/private/completion-store.sqlite" in reason
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    assert any(record.name == "app.core.failures" and f"{type(raw_error).__name__}:" in record.getMessage()
               and "/private/completion-store.sqlite" in record.getMessage() for record in caplog.records)
    with sqlite3.connect((case.workspace / ".boxteam/state/workspace.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT reason FROM persistent_tasks WHERE task_id=?", (task["task_id"],)).fetchone() == (reason,)
        assert connection.execute("SELECT COUNT(*) FROM persistent_task_runs WHERE task_id=?", (task["task_id"],)).fetchone() == (0,)
    before = saver.execution_completions(session_id, thread_id, after_commit_id=0)
    assert len(before.records) == 1 and before.records[0].job_id == accepted["job_id"]
    resumed = await _control(case, current, "resume")
    assert resumed["lifecycle"] == "active"
    await case.plan(session_id, [{"content": "显式恢复后完成新的来源工作。"}])
    following = await _send(case, session_id, "新的来源工作。")
    following_job_id = following["job_id"]
    assert isinstance(following_job_id, str)
    await _job(case, following_job_id)
    delivered, = await _event_runs(case, resumed, 1)
    assert delivered["trigger_payload"]["job_id"] == following["job_id"]
    after = saver.execution_completions(session_id, thread_id, after_commit_id=0)
    assert after.records[0] == before.records[0] and len(after.records) == 2
    case.write_actual("task-source-failure", {"failed": current, "resumed": resumed, "delivered": delivered})


async def test_model_result_read_failure_retains_accepted_evaluation_without_replaying_it(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    case = source_case
    work_id, _work_thread, target = await _target(case)
    judge_id, judge_thread, judge = await _target(case)
    configuration = _model_configuration(target, judge)
    configuration["action"]["delivery_mode"] = "context_only"
    task = await _create(case, configuration)
    case.control.arm_match("judge-accepted", "task.check.model_accepted_before_record", {"task_id": task["task_id"]})
    run = await _begin(case, task, "judge-launch")
    await case.plan(judge_id, [{"content": json.dumps(_answer(run))}])
    _release_match(case, "judge-launch")
    receipt = await asyncio.to_thread(case.control.acknowledged_match, "judge-accepted")
    details = receipt["details"]
    assert isinstance(details, dict)
    derived_id = details["derived_task_id"]
    assert isinstance(derived_id, str)
    completed = await _derived_receipt(case, judge_id, judge_thread, derived_id)
    raw_error = NotFoundError({"native_location": "/private/evaluation-store.sqlite"})
    saver = case.container.checkpointer

    def fail_result(*_args: object, **_kwargs: object) -> None:
        raise raw_error

    with monkeypatch.context() as fault, caplog.at_level(logging.ERROR):
        fault.setattr(saver, "execution_output", fail_result)
        _release_match(case, "judge-accepted")
        failed = await _run(case, task, run, "failed")
    assert failed["delivery"] is None and failed["evaluation"]["derived_task_id"] == derived_id
    assert "stage=model-check-result" in failed["error"] and "error=NotFoundError" in failed["error"]
    assert run["run_id"] in failed["error"] and judge in failed["error"]
    assert "/private/evaluation-store.sqlite" in failed["error"]
    assert any(record.name == "app.core.failures" and f"{type(raw_error).__name__}:" in record.getMessage()
               and "/private/evaluation-store.sqlite" in record.getMessage() for record in caplog.records)
    assert await _derived_receipt(case, judge_id, judge_thread, derived_id) == completed
    assert await case.container.job_service.list(session_id=work_id) == []
    assert await case.container.job_service.list(session_id=judge_id) == []
    response = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
    assert response.status_code == 200 and response.json()["data"]["run"] == failed
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    current = (await case.client.get(f"{ROOT}/{task['task_id']}")).json()["data"]
    assert current["lifecycle"] == "needs_attention" and current["reason"] == failed["error"]
    case.write_actual("task-model-result-failure", {"failed": failed, "current": current})


@pytest.mark.parametrize("boundary", ["before-state", "after-acceptance"])
@pytest.mark.parametrize("mount_missing", ["pause", "fail"])
async def test_generation_failure_preserves_state_policy_and_accepted_job(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, boundary: str, mount_missing: str,
) -> None:
    case = source_case
    session_id, thread_id, _target_uri = await _target(case)
    workspace_id = case.client.headers["X-BoxTeam-Workspace-Id"]
    configuration = generation_configuration(workspace_id, mode="continue_existing", target={
        "workspace_id": workspace_id, "session_id": session_id, "thread_id": thread_id,
    })
    configuration["action"]["generation"]["mount_missing"] = mount_missing
    task = await _create(case, configuration)
    runtime, saver = case.container.persistent_task_runtime, case.container.checkpointer
    jobs = case.container.job_service
    assert isinstance(jobs, JobService)
    entered, release = asyncio.Event(), asyncio.Event()
    original_run = jobs._job_executor.run
    native_locations = ("/private/generation-store.sqlite", r"C:\private\generation-store.sqlite", r"\\target\private\generation-store.sqlite")
    raw_error = (ValueError if boundary == "before-state" else KeyError)("原始生成失败: " + " | ".join(native_locations))

    async def hold_before_provider(job: JobRuntimeStateProtocol) -> str:
        if job.session_id == session_id:
            entered.set()
            await release.wait()
        return await original_run(job)

    async def fail_preview(*_args: object, **_kwargs: object) -> None:
        raise raw_error

    def fail_outcome(*_args: object, **_kwargs: object) -> None:
        raise raw_error

    monkeypatch.setattr(jobs._job_executor, "run", hold_before_provider)
    await case.plan(session_id, [{"content": "原生成任务完成。"}, {"content": "显式重试完成。"}])
    original_job_id: str | None = None
    original_job = None
    original_task = None
    admissions: list[tuple] = []
    if boundary == "after-acceptance":
        case.control.arm_match("generation-accepted", "task.generation.accepted_before_record", {"task_id": task["task_id"]})
    try:
        with monkeypatch.context() as fault, caplog.at_level(logging.ERROR):
            if boundary == "before-state":
                fault.setattr(runtime.generation, "preview", fail_preview)
            run = await _check(case, task)
            if boundary == "after-acceptance":
                await asyncio.to_thread(case.control.acknowledged_match, "generation-accepted")
                fault.setattr(saver, "runtime_execution_outcome", fail_outcome)
                _release_match(case, "generation-accepted")
            failed = await _run(case, task, run, "failed")
        assert native_locations[0] in failed["error"]
        assert "stage=generation-action" in failed["error"] and f"error={type(raw_error).__name__}" in failed["error"]
        assert all(identity in failed["error"] for identity in (task["task_id"], run["run_id"], workspace_id))
        assert any(record.name == "app.core.failures" and f"{type(raw_error).__name__}:" in record.getMessage()
               and native_locations[0] in record.getMessage() for record in caplog.records)
        assert native_locations[0] in caplog.text and "generation-store.sqlite" in caplog.text
        response = await case.client.get(f"{ROOT}/{task['task_id']}")
        assert response.status_code == 200 and response.headers["X-Request-ID"] == response.json()["request_id"]
        current = response.json()["data"]
        assert current["lifecycle"] == ("needs_attention" if mount_missing == "pause" else "active")
        assert current["revision"] == task["revision"] + (1 if mount_missing == "pause" else 0)
        assert current["reason"] == (failed["error"] if mount_missing == "pause" else failed["decision"]["reason"])
        with sqlite3.connect((case.workspace / ".boxteam/state/workspace.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
            stored_error, frozen_state = connection.execute(
                "SELECT error,generation_json FROM persistent_task_runs WHERE run_id=?", (run["run_id"],),
            ).fetchone()
        assert stored_error == failed["error"] and "generation-store.sqlite" not in (frozen_state or "")
        if boundary == "before-state":
            assert frozen_state is None and failed["generation"] is None
            assert await jobs.list(session_id=session_id) == []
            assert case.call_count(session_id, thread_id) == 0
        else:
            await asyncio.wait_for(entered.wait(), 30)
            state = generation_state(case, run)
            assert state["status"] == "failed" and state["prepared_message"] is not None
            original_job_id = state["execution_identity"]["job_id"]
            assert isinstance(original_job_id, str)
            original_job = jobs._jobs[original_job_id]
            original_task = original_job.task
            assert original_task is not None and not original_task.done()
            admissions = case.sql(session_id, thread_id,
                "SELECT job_id,turn_id,admission_idempotency_key,admission_payload_hash FROM executions")
            assert len(admissions) == 1 and admissions[0][:3] == (
                original_job_id, state["execution_identity"]["turn_id"], state["execution_identity"]["admission_idempotency_key"],
            )
            assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM model_calls") == [(0,)]
    finally:
        release.set()
        if boundary == "after-acceptance":
            _release_match(case, "generation-accepted")
        # 红测也必须先让已接受执行正常结束，不能让断言失败制造关闭竞态。
        for pending_job in await jobs.list(session_id=session_id):
            await _job(case, pending_job.job_id)

    if boundary == "after-acceptance":
        assert original_job_id is not None and original_job is not None
        assert jobs._jobs[original_job_id] is original_job and original_job.task is original_task
        assert case.sql(session_id, thread_id,
            "SELECT job_id,turn_id,admission_idempotency_key,admission_payload_hash FROM executions") == admissions
    if mount_missing == "pause":
        current = await _control(case, current, "resume")
    retry = await _check(case, current, "retry-generation")
    recovered = await _run(case, current, retry)
    assert recovered["run_id"] != failed["run_id"] and recovered["error"] is None
    assert await _check(case, current, "retry-generation") == recovered
    response = await case.client.get(f"{ROOT}/{task['task_id']}/runs/{run['run_id']}")
    assert response.status_code == 200 and response.json()["data"]["run"] == failed
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    assert native_locations[0] in response.json()["data"]["run"]["error"]
    with sqlite3.connect((case.workspace / ".boxteam/state/workspace.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT error,generation_json FROM persistent_task_runs WHERE run_id=?", (run["run_id"],)).fetchone() == (stored_error, frozen_state)
    expected_calls = 1 if boundary == "before-state" else 2
    assert len(case.requests()) == expected_calls and len(await jobs.list(session_id=session_id)) == expected_calls
    case.write_actual(f"generation-failure-{boundary}-{mount_missing}", {"failed": failed, "current": current, "recovered": recovered})


@pytest.mark.parametrize("error_kind", ["not-found", "key", "value"])
async def test_generator_import_validation_preserves_native_diagnostics_in_task_reason(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, error_kind: str,
) -> None:
    case = source_case
    workspace_id = case.client.headers["X-BoxTeam-Workspace-Id"]
    payload = {
        "task_id": "gen_history", "source_hash": "a" * 64, "revision": 7, "lifecycle": "paused",
        "configuration": generation_configuration(workspace_id), "workspace_ids": {},
        "created_at": "2026-10-26T00:00:00Z", "updated_at": "2026-10-26T01:00:00Z",
        "runs": [{"run_id": "grun_history", "generator_id": "gen_history", "idempotency_key": "legacy-key",
                  "status": "failed", "trigger_type": "manual", "scheduled_for": "2026-10-26T01:00:00Z",
                  "error": "旧历史错误原文，保留导入事实。"}],
    }
    locations = ("/private/import-store.sqlite", r"C:\private\import-store.sqlite", r"\\target\private\import-store.sqlite")
    raw_detail = "原始导入校验失败: " + " | ".join(locations)
    raw_error = (NotFoundError({"native_location": raw_detail}) if error_kind == "not-found" else
                 KeyError(raw_detail) if error_kind == "key" else ValueError(raw_detail))

    async def fail_validation(*_args: object, **_kwargs: object) -> None:
        raise raw_error

    endpoint = ROOT + "/imports/session-generators"
    with monkeypatch.context() as fault, caplog.at_level(logging.ERROR):
        fault.setattr(case.container.persistent_task_runtime.generation, "validate_definition", fail_validation)
        installed = await case.client.post(endpoint, json=payload)
        assert installed.status_code == 200, installed.text
        assert installed.headers["X-Request-ID"] == installed.json()["request_id"]
    current = (await case.client.get(ROOT + "/gen_history")).json()["data"]
    assert current["revision"] == 7 and current["lifecycle"] == "needs_attention"
    reason = current["reason"]
    assert "stage=generator-import-validation" in reason and f"error={type(raw_error).__name__}" in reason
    assert workspace_id in reason and "gen_history" in reason
    assert locations[0] in reason
    assert any(record.name == "app.core.failures" and f"{type(raw_error).__name__}:" in record.getMessage()
               and locations[0] in record.getMessage() for record in caplog.records)
    assert str(raw_error) in caplog.text
    with sqlite3.connect((case.workspace / ".boxteam/state/workspace.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT reason FROM persistent_tasks WHERE task_id='gen_history'").fetchone() == (reason,)
    historical, = (await case.client.get(ROOT + "/gen_history/runs")).json()["data"]["items"]
    assert historical["phase"] == "failed" and historical["error"] == payload["runs"][0]["error"]
    assert historical["generation"]["error"] == historical["error"]

    # 修复后沿原管理入口恢复；同一导入重试不能覆盖新revision或历史正文。
    resumed = await _control(case, current, "resume")
    assert resumed["lifecycle"] == "active" and resumed["revision"] == 8
    assert (await case.client.post(endpoint, json=payload)).status_code == 200
    assert (await case.client.get(ROOT + "/gen_history")).json()["data"] == resumed
    assert (await case.client.get(ROOT + "/gen_history/runs")).json()["data"]["items"] == [historical]
    assert case.requests() == []
    case.write_actual(f"import-validation-{error_kind}", {"failed_import": current, "resumed": resumed, "history": historical})
