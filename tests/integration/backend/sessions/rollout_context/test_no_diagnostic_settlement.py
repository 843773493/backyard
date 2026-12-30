"""对照请求诊断的正常发布、容量拒绝和关闭采集，经真实工作区 API、SDK 回放和业务账本复核重复通知。"""

import asyncio
import json

import pytest

from app import main
from app.core.job_event_bus import EventType
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.llm_request_logs import pending
from app.testing.model_stream import responses_frames
from tests.integration.backend.agents.test_provider_fallback_boundary import (
    fallback_backend as fallback_backend,  # noqa: PLC0414
)
from tests.integration.backend.sessions import itemized_dispatch_helpers
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_persistent_tasks import _target
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
    _tool_reply,
    _wait_until,
    _wire_text,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.goal_control import goal_control_payload


def _configure_diagnostics(container, mode, monkeypatch):
    if mode == "capacity":
        monkeypatch.setattr(pending, "_MAX_RECORDS", 0)
    elif mode == "disabled":
        # 在首次建图前不注入可选日志中间件，保留真实模型调用及工具执行。
        monkeypatch.setattr(container.agent_execution_service, "_model_logs", None)


async def _assert_diagnostics(container, workspace, mode):
    queue = container.llm_request_log_reader.pending
    await asyncio.to_thread(queue.flush)
    if mode == "capacity":
        assert queue.counts["capacity"] > 0
    else:
        assert not queue.counts
    if mode != "enabled":
        assert not list((workspace / ".bkyd/sessions").glob("**/logs/llm_requests/*"))


def _received(case):
    return [e["operation_id"] for e in case.control.events if e["phase"] == "model.request_received"]


@pytest.mark.parametrize("diagnostics", ["capacity", "disabled"])
@pytest.mark.parametrize("fallback_backend", ["no_backup"], indirect=True)
async def test_attempts_keep_missing_usage_and_cache_after_duplicate_delivery(fallback_backend, diagnostics, monkeypatch):
    # SDK 的 UsageCall 排除录制回放。这里仅替换上游服务器响应，走实际 TCP、认证和重试。
    client, workspace, context, state, _ = fallback_backend
    container = main.app.state.workspace_container_registry.get(read_workspace_id(workspace))
    _configure_diagnostics(container, diagnostics, monkeypatch)
    session = await create_session(client, "计量不依赖诊断")
    record = state.record

    def receive(*args):
        ordinal = record(*args)
        state.responses_failure = "http" if ordinal == 1 else None
        return ordinal

    def reply(*, response_id, model, output, usage):
        reported = {
            2: {**usage, "input_tokens_details": {"cached_tokens": 3}},
            3: None,
            4: {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        }[len(state.requests)]
        frames = responses_frames(response_id=response_id, model=model, output=output, usage=reported)
        # 创建帧没有用量，缓存和零值都必须从最终帧取得。
        frames[0].payload["response"].pop("usage", None)
        return frames

    monkeypatch.setattr(state, "record", receive)
    monkeypatch.setattr(itemized_dispatch_helpers, "responses_frames", reply)
    for text in ("重试后报告缓存", "上游未报告用量", "上游明确报告零用量"):
        sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": text}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        accepted = sent.raise_for_status().json()["data"]
        await wait_for_job_done(client, accepted["job_id"])
    assert [r["path"] for r in state.requests] == ["/v1/responses"] * 4
    assert state.requests[0]["body"] == state.requests[1]["body"]
    service = container.provider_usage

    def attempts():
        return service.details(start_day="0001-01-01", end_day="9999-12-31")

    await _wait_until(lambda: len(attempts()) >= 4)
    rows = attempts()
    before = service.store.page()
    (context.artifacts_dir / "usage.json").write_text(json.dumps({
        "diagnostics": diagnostics, "attempts": [row.model_dump() for row in rows], "page": before,
    }, indent=2), encoding="utf-8")
    assert len({row.attempt_id for row in rows}) == len(rows) == 4
    assert all((row.session_id, row.thread_id) == (session, accepted["thread_id"]) for row in rows)
    zero, missing, known, failed = rows
    assert failed.status == "failed" and known.status == missing.status == zero.status == "succeeded"
    assert known.retry and not failed.retry and not missing.retry and not zero.retry
    assert known.quantities["input_tokens"] == 10 and known.quantities["output_tokens"] == 1
    assert known.quantities["cache_read_tokens"] == 3
    assert not failed.quantities and not missing.quantities
    assert zero.quantities == {"input_tokens": 0, "output_tokens": 0}
    metrics = [group["metrics"] for group in before["groups"]]
    assert sum(m["attempts"] for m in metrics) == 4 and sum(m["retries"] for m in metrics) == 1
    assert sum(m["cache_samples"] for m in metrics) == 1 and sum(m["cache_read_tokens"] for m in metrics) == 3
    for key in ("input_tokens", "output_tokens"):
        assert sum(m["quantity_samples"].get(key, 0) for m in metrics) == 2
    service.store.commit(rows)
    assert attempts() == rows and service.store.page() == before
    await _assert_diagnostics(container, workspace, diagnostics)


@pytest.mark.parametrize("diagnostics", ["enabled", "capacity", "disabled"])
@pytest.mark.parametrize("source_case", [{"model_protocol": "responses", "request_log_records": 2}], indirect=True)
async def test_duplicate_goal_end_keeps_budget_and_write_once(source_case: RuntimeSourceCase, diagnostics, monkeypatch):
    case = source_case
    # 拉长批次间隔，覆盖 Goal 更新与尚在排队的工具结果交叠。
    monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 10)
    _configure_diagnostics(case.container, diagnostics, monkeypatch)
    session, thread, _ = await _target(case)
    path = case.workspace / "goal-proof.txt"
    first, last = await case.plan(session, [
        _tool_reply("write_file", {"file_path": path.name, "content": "仅写一次"}, "budget-write"),
        {"content": "原执行已收尾"},
    ], usage={"input_tokens": 7, "output_tokens": 4, "total_tokens": 11})
    events = []

    async def capture(event):
        if event.type in (EventType.JOB_COMPLETED, EventType.JOB_FAILED):
            events.append(event)

    runtime = case.container.persistent_task_runtime
    bus = case.container.job_event_bus
    await bus.register_durable_listener(capture)
    try:
        goal_path = f"/api/v1/sessions/{session}/goal"
        start = await case.client.put(goal_path, json=await goal_control_payload(case.client, session, {
            "objective": "只写一次文件，随后报告", "token_budget": 10,
        }))
        goal = start.raise_for_status().json()["data"]["goal"]
        await _wait_until(lambda: bool(events))
    finally:
        await bus.unregister_durable_listener(capture)
    ended, = events
    await _job(case, ended.job_id)
    wire = case.request(last)
    assert not wire.get("tools") and "预算已耗尽" in _wire_text(wire["input"])
    assert [item["call_id"] for item in wire["input"] if item.get("type") == "function_call_output"] == ["budget-write"]
    await runtime.on_event(ended)
    await runtime.on_event(ended)
    await runtime.stop()
    settled = (await case.client.get(goal_path)).raise_for_status().json()["data"]["goal"]
    assert settled["status"] == "budget_limited" and settled["tokens_used"] == 22
    accounting = runtime.store.goal_job_accounting(goal["goal_id"], ended.job_id)
    assert accounting.settled and accounting.tokens == 22
    assert case.sql(session, thread, "SELECT job_id FROM runtime_execution_wakeups") == [(ended.job_id,)]
    assert _received(case) == [first, last]
    assert [e["operation_id"] for e in case.control.events if e["phase"] == "agent.tool.before_invoke"] == [
        first + ":tool-call:budget-write",
    ]
    assert path.read_text(encoding="utf-8") == "仅写一次"
    calls = case.sql(session, thread, """
        SELECT m.outcome, a.status, a.outcome FROM model_calls m
        LEFT JOIN context_assemblies a ON a.assembly_id=m.assembly_id AND a.model_call_id=m.model_call_id
        ORDER BY m.attempt
    """)
    assert calls == [("completed", "terminal", "completed")] * 2
    await _assert_diagnostics(case.container, case.workspace, diagnostics)
    by_call = f"/api/v1/sessions/{session}/threads/{thread}/llm-request-logs/by-model-call"
    statuses = [(await case.client.get(f"{by_call}/{call}")).status_code for call in (first, last)]
    assert statuses == ([200, 200] if diagnostics == "enabled" else [404, 404])
    case.write_actual("budget", {
        "goal": settled, "events": case.control.events, "calls": calls,
        "diagnostics": diagnostics, "log_statuses": statuses, "drops": case.container.llm_request_log_reader.pending.counts,
    })


@pytest.mark.parametrize("diagnostics", ["capacity", "disabled"])
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_repeated_terminal_child_report_keeps_one_parent_delivery(source_case: RuntimeSourceCase, diagnostics, monkeypatch):
    case = source_case
    _configure_diagnostics(case.container, diagnostics, monkeypatch)
    session = await create_session(case.client, "重复投递子执行终态")
    parent = await case.container.session_service.resolve_main_thread(session)
    child = "thr_" + case.control.next_uuid("thr")
    child_call, = await case.plan(session, [{"content": "unique-child-proof"}], thread_id=child)
    first, last = await case.plan(session, [
        _tool_reply("task", {"description": "只返回一次结果"}, "delegate"), {"content": "已接收子任务结果"},
    ])
    barrier = (first + ":tool-call:delegate", "test.tool_result.accepted")
    case.control.arm(*barrier)
    try:
        accepted = await _send(case, session, "委派一次任务")
        await asyncio.to_thread(case.control.acknowledged, *barrier, 45)
        await _wait_until(lambda: any(e["phase"] == "background_result.committed" for e in case.control.events))
        (child_job,), = case.sql(session, child, "SELECT job_id FROM executions")
        with case.container.session_service.path_resolver.control_access.open(session, read_only=True) as control:
            intent = control.find_initial_execution_intent_by_job_id(child_job)
        assert intent is not None and intent.thread_id == child
        deliver = case.container.delegated_result_delivery.deliver_intent
        await deliver(intent)
    finally:
        case.control.release(*barrier)
    await _job(case, accepted["job_id"])
    await deliver(intent)
    assert _received(case) == [first, child_call, last]
    assert _wire_text(case.request(last)["messages"]).count("unique-child-proof") == 1
    assert [e["phase"] for e in case.control.events].count("background_result.committed") == 1
    assert case.sql(session, parent, "SELECT composer_result FROM execution_queue WHERE result_batch IS NOT NULL") == [("applied",)]
    assert case.sql(session, parent, "SELECT job_id FROM executions") == [(accepted["job_id"],)]
    await _assert_diagnostics(case.container, case.workspace, diagnostics)
    case.write_actual("child-report", {"diagnostics": diagnostics, "child_job": child_job, "events": case.control.events})
