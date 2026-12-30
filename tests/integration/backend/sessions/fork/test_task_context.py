"""真实 task/Provider 上下文，以及同一委派创建记录的中断恢复。"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from pydantic import TypeAdapter

from app.core import thread_creation
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.identifier import create_prefixed_id
from app.core.job_context import (
    reset_current_model_plan_binding,
    set_current_model_plan_binding,
)
from app.core.resource_uri import thread_resource_uri
from app.core.session_control_store import SessionControlStore
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.domain.itemized.execution_queue import MessageSubmissionConflictError
from app.prompting import PromptSection, internal_message_factory
from app.schemas.internal_v2.session import (
    SessionForkRequest,
    SessionTaskCompletedContext,
    SessionTaskContext,
    SessionTaskEmptyContext,
)
from app.services.business import session_context_fork_service as fork_module
from app.services.business.session_context_fork_service import SessionContextForkService
from app.services.infrastructure.rollout_context.checkpoint import fork_owner
from app.services.infrastructure.rollout_context.fork.source_capture import (
    read_captured_snapshot,
)
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBindingWorker,
)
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
from tests.support.e2e_control.harness import control_request
from tests.support.fork_deadline import ForkDeadlineRegistry

pytestmark = pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)


@pytest.fixture
def deadlines(source_case: RuntimeSourceCase):
    registry = ForkDeadlineRegistry(source_case.artifacts_dir)
    try:
        yield registry
    finally:
        registry.close()


async def _completed_parent(case: RuntimeSourceCase) -> tuple[str, str, str]:
    session_id = await create_session(case.client, "task 上下文来源")
    await case.plan(session_id, [{"content": "task-history-answer-unique"}])
    accepted = await _send(case, session_id, "task-history-question-unique")
    job = await _job(case, accepted["job_id"])
    return session_id, job["thread_id"], accepted["job_id"]


def _first_response_item(case: RuntimeSourceCase, session_id: str, thread_id: str) -> str:
    """选真正可见的正文 item，避免误把 Turn 结束项当作回答起点。"""
    item_id, = case.sql(session_id, thread_id,
        "SELECT member.item_id FROM checkpoint_namespace_state namespace JOIN branches branch "
        "ON branch.branch_id=namespace.active_branch_id JOIN context_view_items member ON member.view_id=branch.head_view_id "
        "JOIN item_catalog item USING(item_id) WHERE namespace.checkpoint_ns='' AND member.visible=1 "
        "AND member.context_selected=1 AND item.semantic_kind='assistant_output' ORDER BY member.context_ordinal LIMIT 1")[0]
    return item_id


async def _send_thread(case: RuntimeSourceCase, session_id: str, thread_id: str, content: str):
    response = await case.client.post(f"/api/v1/sessions/{session_id}/threads/{thread_id}/messages", json=with_message_run_operation_id({
        "message": {"content": content}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _idle_child(case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, session_id: str, main: str, key: str):
    uri = thread_resource_uri(case.container.session_service.workspace_id, session_id, main)
    deadline = deadlines.for_operation(target=session_id, operation_key=key)
    source = case.container.checkpointer.forks.source
    point = await deadline.wait(source.preflight_fork(
        source_session_id=session_id, source_owner=source.resolve_thread_owner(session_id, main), mode="last_completed_turn_fork",
    ), "public fork source")
    request = SessionForkRequest(
        idempotency_key=key, source_uri=uri, target_container_uri=uri, mode="last_completed_turn_fork",
        source_view_id=point.source_view_id, source_view_revision=point.source_view_revision, anchor_item_id=point.anchor_item_id,
    )
    with _seed_trace({"gateway_id": case.gateway_id, "request_id": None}):
        result = await deadline.wait(case.container.session_context_fork_service.fork(request), "public idle fork")
    deadline.complete()
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id) as owner:
        record = owner.control_store.get_thread_creation_record(case.container.session_context_fork_service._creation_key(key))
        assert (record.purpose, record.initial_state, record.delegation_id, record.admission_intent) == ("fork", "idle", None, None)
        assert not owner.control_store.list_initial_execution_intents()
        assert not owner.control_store.list_team_memberships()
    return result.thread_id


async def test_deleted_fork_is_not_recovered_or_replayed(source_case: RuntimeSourceCase):
    case = source_case
    session, main, _ = await _completed_parent(case)
    uri = thread_resource_uri(case.container.session_service.workspace_id, session, main)
    fork_route = f"/api/v1/sessions/{session}/fork-context"
    request = {
        "idempotency_key": "delete-published-fork", "source_uri": uri, "target_container_uri": uri,
        "mode": "view_prefix_fork", "anchor_item_id": _first_response_item(case, session, main),
    }
    created = await case.client.post(fork_route, json=request)
    assert created.status_code == 200, created.text
    child = created.json()["data"]["thread_id"]
    sessions = case.container.session_service
    path = sessions.path_resolver.resolve_thread_node(session, child)
    selection = await sessions.thread_selection(session, child)
    deleted = await case.client.put(
        f"/api/v1/sessions/{session}/threads/{child}/deletion",
        headers={"X-Backyard-Navigation-Actor": "user:fork-test"},
        json={
            "operation_id": create_prefixed_id("op"),
            "expected_session_node_revision": selection.session_node_revision,
            "expected_thread_catalog_revision": selection.thread_catalog_revision,
        },
    )
    assert deleted.status_code == 200 and deleted.json()["data"]["state"] == "deleting", deleted.text
    await _wait_until(lambda: not path.exists())
    assert not case.container.session_context_fork_service.has_pending_work(session, child)
    replay = await case.client.post(fork_route, json=request)
    assert replay.status_code == 409 and "thread_deleted" in replay.text, replay.text
    assert not path.exists()


@contextmanager
def _seed_trace(seed, *, model_binding=None):
    gateway = set_current_gateway_id(seed["gateway_id"])
    request = set_current_request_id(seed["request_id"])
    plan = set_current_model_plan_binding(model_binding) if model_binding is not None else None
    try:
        yield
    finally:
        if plan is not None:
            reset_current_model_plan_binding(plan)
        reset_current_request_id(request)
        reset_current_gateway_id(gateway)


def _parent_model_binding(case: RuntimeSourceCase, session: str, thread: str, job: str):
    saver = case.container.checkpointer
    admission = saver.execution_admission_for_job(session, thread_id=thread, job_id=job)
    binding = saver.execution_model_plan_binding(admission)
    assert binding is not None
    return binding


def _completed_delegated_result(case: RuntimeSourceCase, session_id: str, thread_id: str, delegation_id: str) -> bool:
    receipt = case.container.runtime_source_dispatcher.background_result_receipt(
        session_id, thread_id, idempotency_key=f"subagent-result:{delegation_id}",
    )
    return receipt is not None and receipt.execution_id is not None and (
        case.container.checkpointer.runtime_execution_outcome(session_id, thread_id, receipt.execution_id) == "completed"
    )


@pytest.mark.parametrize("mode", ["empty", "last_completed_turn_fork", "view_prefix_fork", "view_prefix_before"])
async def test_model_task_first_request_uses_selected_history(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id, parent_thread, _ = await _completed_parent(case)
    selection = None
    if mode == "last_completed_turn_fork":
        selection = {"mode": "last_completed_turn_fork"}
    if mode.startswith("view_prefix"):
        item_id = _first_response_item(case, session_id, parent_thread)
        selection = {"mode": "view_prefix_fork", "item_id": item_id}
        if mode == "view_prefix_before":
            selection["anchor_mode"] = "before"
        source = case.container.checkpointer.forks.source
        original_capture = source._capture_fork_source_snapshot

        async def capture_after_committed_call(**kwargs):
            storage = case.container.checkpointer._storage.storage
            rows = [json.loads(line) for line in storage.jsonl_path(session_id, thread_id=parent_thread).read_bytes().splitlines()]
            calls = [row for row in rows if row.get("semantic_kind") == "tool_call" and "call_task_context" in json.dumps(row)]
            assert calls, "task canonical tool-call 必须先提交，再进入 item 定位/capture"
            assert all(case.sql(session_id, parent_thread, "SELECT 1 FROM item_catalog WHERE item_id=?", (row["item_id"],)) for row in calls)
            return await original_capture(**kwargs)

        async def reject_preflight(**kwargs):
            raise AssertionError("item-only task 不得先冻结预览再捕获")

        monkeypatch.setattr(source, "_capture_fork_source_snapshot", capture_after_committed_call)
        monkeypatch.setattr(source, "preflight_fork", reject_preflight)
    arguments = {"description": "task-private-seed-unique：独立完成检查"}
    if selection is not None:
        arguments["context"] = selection
    case.control.arm_match("task-child", "thread.runtime.acquired", {
        "session_id": session_id, "task_trigger": "seed",
    })
    _, parent_resume, _ = await case.plan(session_id, [
        _tool_reply("task", arguments, "call_task_context"),
        {"content": "task-parent-dispatched"}, {"content": "task-parent-report-ack"},
    ])
    deadline = deadlines.for_operation(target=f"{session_id}/{parent_thread}", operation_key="model-task")
    accepted = await _send(case, session_id, "task-parent-inflight-unique")
    child = await deadline.wait(asyncio.to_thread(case.control.acknowledged_match, "task-child"), "child published and admitted")
    deadline.complete()
    child_thread = child["details"]["thread_id"]
    try:
        child_call, = await case.plan(session_id, [{"content": "task-child-result-unique"}], thread_id=child_thread)
    finally:
        control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": "task-child",
        })
    await _job(case, accepted["job_id"])
    factory = case.container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id) as owner:
        intent, = owner.control_store.list_initial_execution_intents()
        record = owner.control_store.get_thread_creation_record(intent.creation_idempotency_key)
        (child_row,) = owner.control_store.list_child_thread_rows()
        assert not owner.control_store.list_team_memberships()
    await _job(case, intent.job_id)
    await _wait_until(lambda: _completed_delegated_result(case, session_id, parent_thread, record.delegation_id))
    wire = _wire_text(case.request(child_call)["messages"])
    assert "task-private-seed-unique" in wire
    assert ("task-history-question-unique" in wire) == (mode != "empty")
    assert ("task-history-answer-unique" in wire) == (mode in {"last_completed_turn_fork", "view_prefix_fork"})
    assert "task-parent-inflight-unique" not in wire
    assert "call_task_context" not in wire
    assert (child_row.thread_id, child_row.delegation_id, child_row.title) == (
        child_thread, record.delegation_id, "task 上下文来源-1",
    )
    _, next_title, _ = factory.branch_labels(session_id, parent_thread)
    assert next_title == "task 上下文来源-2"
    assert record.purpose == "task" and record.initial_state == "running"
    assert (record.request_intent_json is not None) == (mode != "empty")
    assert (record.fork_completion_json is not None) == (mode != "empty")
    assert case.sql(session_id, child_thread,
        "SELECT execution_id,outcome FROM executions WHERE thread_id=?", (child_thread,)) == [
            (intent.execution_binding_id, "completed"),
        ]
    capture = case.container.session_service.path_resolver.catalog_store.get_fork_source_capture(
        creation_key=record.thread_creation_idempotency_key,
    )
    assert (capture is not None) == (mode != "empty")
    storage = case.container.checkpointer._storage.storage
    parent_lines = storage.jsonl_path(session_id, thread_id=parent_thread).read_bytes().splitlines()
    child_lines = set(storage.jsonl_path(session_id, thread_id=child_thread).read_bytes().splitlines())
    historical_lines = [line for line in parent_lines
                        if b"task-history-question-unique" in line or b"task-history-answer-unique" in line]
    assert historical_lines
    if mode in {"empty", "last_completed_turn_fork"}:
        assert all((line in child_lines) == (mode == "last_completed_turn_fork") for line in historical_lines)
    if mode.startswith("view_prefix"):
        assert json.loads(capture.request_json)["source_view_id"] is None
        assert json.loads(record.request_intent_json)["source_point"] is None
        assert capture.captured_point.anchor_item_id == item_id

    if mode.startswith("view_prefix"):
        newest, = case.sql(session_id, parent_thread,
            "SELECT view.view_id FROM context_views view JOIN context_view_items member USING(view_id) "
            "WHERE member.item_id=? AND member.visible=1 AND member.context_selected=1 AND view.view_kind<>'checkpoint_messages' "
            "ORDER BY view.creation_sequence DESC LIMIT 1", (item_id,))[0]
        assert newest != capture.captured_point.source_view_id
        frozen_capture = capture

    # 父线程已经新增 Turn/报告；同调用重试不得再取来源 latest。
    async def unexpected_preflight(**_kwargs):
        raise AssertionError("已冻结 task 重试不得再次 preflight")

    monkeypatch.setattr(case.container.checkpointer.forks.source, "preflight_fork", unexpected_preflight)
    seed, reference = json.loads(record.task_seed), json.loads(record.task_reference)
    expected_uri = thread_resource_uri(case.container.session_service.workspace_id, session_id, child_thread,
                                      gateway_authority=seed["gateway_id"])
    assert expected_uri in _wire_text(case.request(parent_resume)["messages"])
    kwargs = {"parent_session_id": session_id, "parent_thread_id": parent_thread,
              "parent_agent_id": seed["agent_id"], "parent_job_id": seed["parent_job_id"],
              "parent_tool_call_id": seed["parent_tool_call_id"], "description": seed["description"],
              "subagent_type": seed["subagent_type"]}
    with _seed_trace(seed):
        replay = deadlines.for_operation(target=child_thread, operation_key="task-replay")
        repeated = await replay.wait(case.container.session_subagent_service.delegate(
            **kwargs, context=TypeAdapter(SessionTaskContext).validate_python(seed["context"])), "task replay")
        replay.complete()
        assert repeated.child_thread_id == child_thread and repeated.frozen_job_id == intent.job_id
        assert repeated.child_thread_uri == expected_uri
        with pytest.raises(RuntimeError, match="冲突|conflict"):
            await case.container.session_subagent_service.delegate(
                **kwargs, context=SessionTaskCompletedContext() if mode == "empty" else SessionTaskEmptyContext(),
            )
    if mode.startswith("view_prefix"):
        assert case.container.session_service.path_resolver.catalog_store.get_fork_source_capture(
            creation_key=record.thread_creation_idempotency_key,
        ) == frozen_capture
    assert reference["parent_thread_id"] == parent_thread
    with factory.for_owner_session(session_id) as owner:
        assert len(owner.control_store.list_initial_execution_intents()) == 1
        assert len(owner.control_store.list_child_thread_rows()) == 1
    case.write_actual(f"task-context-{mode}", {"child_request": case.request(child_call),
                      "child_thread_id": child_thread, "delegation_id": record.delegation_id,
                      "job_id": intent.job_id})


@pytest.mark.parametrize("dispatch_state", ["settled", "pending"])
async def test_task_result_startup_recovers_frozen_delivery(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, dispatch_state: str,
) -> None:
    case = source_case
    container = case.container
    session, parent, _ = await _completed_parent(case)
    dispatcher = container.runtime_source_dispatcher
    saver = container.checkpointer

    with monkeypatch.context() as interruption:
        case.control.arm_match("task-result-child", "thread.runtime.acquired", {
            "session_id": session, "task_trigger": "seed",
        })
        _, _, report_call = await case.plan(session, [
            _tool_reply("task", {"description": "验证冻结委派结果"}, "call_frozen_task_result"),
            {"content": "父执行结束"}, {"content": "确认原委派结果"},
        ])
        accepted = await _send(case, session, "创建委派任务")
        event = await asyncio.to_thread(case.control.acknowledged_match, "task-result-child")
        try:
            await case.plan(session, [{"content": "original-frozen-child-result"}], thread_id=event["details"]["thread_id"])
            await _job(case, accepted["job_id"])
            if dispatch_state == "pending":
                # 模拟结果队列已经提交，进程尚未来得及启动接续。
                interruption.setattr(container.job_service, "dispatch_composer_input", AsyncMock())
        finally:
            control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
                "action": "release_match", "barrier_id": "task-result-child",
            })
        await _job(case, event["details"]["job_id"])
        with container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
            intent, = owner.control_store.list_initial_execution_intents()
        delegation_id = intent.admission_idempotency_key
        key = f"subagent-result:{delegation_id}"

        def receipt():
            return dispatcher.background_result_receipt(session, parent, idempotency_key=key)

        await _wait_until(lambda: receipt() is not None)
        if dispatch_state == "settled":
            await _wait_until(lambda: _completed_delegated_result(case, session, parent, delegation_id))

    before = receipt()
    assert before is not None and before.disposition == ("opened" if dispatch_state == "settled" else "pending_steering")
    output = saver.execution_output

    def changed_projection(*args, **kwargs):
        return "changed-child-result", output(*args, **kwargs)[1]

    projection = Mock(side_effect=changed_projection)
    calls = case.call_count(session, parent)
    monkeypatch.setattr(saver, "execution_output", projection)
    child_thread = event["details"]["thread_id"]
    admission_for_job = saver.execution_admission_for_job

    def reject_parent_history(session_id: str, *, thread_id: str, job_id: str):
        if thread_id == parent:
            raise AssertionError("已持久接收的委派回报恢复不得重新读取父历史")
        return admission_for_job(session_id, thread_id=thread_id, job_id=job_id)

    monkeypatch.setattr(saver, "execution_admission_for_job", reject_parent_history)
    assert not container.thread_initial_execution_service.has_pending_work(session, child_thread)
    await container.thread_initial_execution_service.recover_thread(session, child_thread)
    await _wait_until(lambda: _completed_delegated_result(case, session, parent, delegation_id))
    assert not any(call.args[1] in {child_thread, parent} for call in projection.call_args_list)
    after = receipt()
    assert after is not None and after.disposition == "opened" and after.job_id
    assert (after.operation_id, after.message_id, after.received_commit_id, after.submission_hash) == (
        before.operation_id, before.message_id, before.received_commit_id, before.submission_hash,
    )
    if before.disposition == "opened":
        assert after == before
    origin = admission_for_job(session, thread_id=parent, job_id=accepted["job_id"])
    with pytest.raises(MessageSubmissionConflictError, match="原提交不一致"):
        await dispatcher.submit_background_result(
            session, parent,
            internal_message_factory.build(kind="session_message", control="原操作的新消息", sections=(
                PromptSection("control_context", {"source_id": delegation_id}),
                PromptSection("session_message", "不同正文"),
            ), metadata={"source": "send_message_to_thread", "kind": "result"}),
            source_id=f"subagent:{delegation_id}:result", idempotency_key=key,
            batch=f"delegation:{origin.execution_id}", source_execution_id=origin.execution_id,
        )
    assert case.call_count(session, parent) == calls + int(dispatch_state == "pending")
    wire = _wire_text(case.request(report_call)["messages"])
    assert "original-frozen-child-result" in wire and "changed-child-result" not in wire

    # 仅破坏此用例隔离副本。即使查询不到队列行，接收提交仍证明不能重新发送。
    if dispatch_state == "settled":
        case.sql(session, parent, "DELETE FROM execution_queue WHERE composer_operation_id=?", (before.operation_id,))
    else:
        case.sql(session, parent, "DELETE FROM execution_queue_revision")
    with pytest.raises(RuntimeError, match="无法核实后台结果的原队列回执"):
        await container.thread_initial_execution_service.recover_thread(session, child_thread)
    assert not projection.called
    assert case.call_count(session, parent) == calls + int(dispatch_state == "pending")



@pytest.mark.parametrize("phase", ["thread.creation.prepared", "copy.target.prepared", "materialized", "published",
                                    "copy.source.before_captured_cas", "copy.source.captured"])
async def test_task_context_recovers_original_creation_and_initial_intent(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    case, container = source_case, source_case.container
    session_id, parent_thread, parent_job = await _completed_parent(case)
    model_binding = _parent_model_binding(case, session_id, parent_thread, parent_job)
    # 此组只验证创建与真实准入，Job 执行已由上组验证。
    monkeypatch.setattr(container.session_subagent_service, "_bind_owner", AsyncMock())
    forks = container.session_context_fork_service
    delegate = {"parent_session_id": session_id, "parent_thread_id": parent_thread, "parent_agent_id": "default",
                "parent_job_id": parent_job, "parent_tool_call_id": "task-recovery-call",
                "description": "task-recovery-seed", "subagent_type": "general-purpose", "context": TypeAdapter(SessionTaskContext).validate_python({
                    "mode": "view_prefix_fork", "item_id": _first_response_item(case, session_id, parent_thread),
                })}
    prefix = phase.startswith("copy.source.")
    deadline = deadlines.for_operation(target=session_id, operation_key="task-recovery")
    original_materialize = forks._materialize
    original_publish = SessionControlStore.publish_thread_creation_record

    async def stop_at_phase(key, current_phase, **_kwargs):
        if current_phase == phase:
            raise asyncio.CancelledError("模拟创建 owner 中断")

    async def materialize_then_stop(*args, **kwargs):
        await original_materialize(*args, **kwargs)
        raise asyncio.CancelledError("模拟物化后中断")

    def publish_then_stop(control, *args, **kwargs):
        original_publish(control, *args, **kwargs)
        raise asyncio.CancelledError("模拟发布后中断")

    with monkeypatch.context() as failure:
        if prefix:
            failure.setattr(fork_owner, "observe_phase", stop_at_phase)
        elif phase in {"thread.creation.prepared", "copy.target.prepared"}:
            failure.setattr(thread_creation if phase.startswith("thread") else fork_module, "observe_phase", stop_at_phase)
        elif phase == "materialized":
            failure.setattr(forks, "_materialize", materialize_then_stop)
        else:
            failure.setattr(SessionControlStore, "publish_thread_creation_record", publish_then_stop)
        with pytest.raises(asyncio.CancelledError), _seed_trace(
            {"gateway_id": case.gateway_id, "request_id": None}, model_binding=model_binding,
        ):
            await deadline.wait(container.session_subagent_service.delegate(**delegate), "injected task interruption")
    factory = container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id) as owner:
        rows = owner.control_store.connection.execute("SELECT thread_creation_idempotency_key FROM thread_creation_records").fetchall()
        key, = rows[0]
        frozen = owner.control_store.get_thread_creation_record(key)
        assert frozen.state == ("published" if phase == "published" else "preparing")
        assert len(owner.control_store.list_child_thread_rows()) == (1 if phase == "published" else 0)
        assert len(owner.control_store.list_initial_execution_intents()) == (1 if phase == "published" else 0)
    capture = container.session_service.path_resolver.catalog_store.get_fork_source_capture(creation_key=key)
    actual_point = capture.captured_point if capture is not None and capture.source_point_json is not None else None
    marker_hash = capture.marker_sha256 if capture is not None else None
    if prefix:
        assert capture.state == ("preparing" if phase.endswith("before_captured_cas") else "source_captured")
        snapshot, marker_hash = read_captured_snapshot(container.checkpointer._storage.storage.sessions_dir, capture)
        actual_point = snapshot.source_point
    if phase == "materialized" or prefix:
        await case.plan(session_id, [{"content": "task-recovery-later-answer"}])
        later = await _send(case, session_id, "task-recovery-later-question")
        await _job(case, later["job_id"])

    async def no_new_preflight(**_kwargs):
        raise AssertionError("task 启动恢复不能重选父 Thread latest")

    monkeypatch.setattr(container.checkpointer.forks.source, "preflight_fork", no_new_preflight)
    # 新编排实例读取原持久记录，不依赖首次调用的闭包或内存 intent。
    restarted = SessionContextForkService(
        session_service=container.session_service, checkpointer=container.checkpointer,
        thread_creation_factory=factory, goal_service=container.goal_service,
        resource_owners={"terminal": container.terminal_resource_owner, "browser": container.browser_resource_owner},
    )
    await deadline.wait(restarted.recover_thread(session_id, frozen.child_thread_id), "recover frozen task creation")
    deadline.complete()
    replay = deadlines.for_operation(target=session_id, operation_key="task-recovery-replay")
    await replay.wait(restarted.recover_thread(session_id, frozen.child_thread_id), "idempotent recovery")
    replay.complete()
    with factory.for_owner_session(session_id) as owner:
        record = owner.control_store.get_thread_creation_record(key)
        intent, = owner.control_store.list_initial_execution_intents()
        assert (record.child_thread_id, record.request_intent_json, record.preimage_hash) == (
            frozen.child_thread_id, frozen.request_intent_json, frozen.preimage_hash,
        )
        assert record.state == "published" and record.fork_completion_json is not None
        assert not owner.control_store.list_team_memberships()
        assert len(owner.control_store.list_child_thread_rows()) == 1
        for expected_outcome in ("bound", "skipped_not_pending"):
            worker = InitialExecutionBindingWorker(store=owner.control_store, claim_owner="task-test", binder=container.thread_initial_execution_service.binder)
            worker.start()
            try:
                attempt = worker.bind_one(owner.control_store.get_initial_execution_intent(key))
                assert attempt.outcome == expected_outcome
            finally:
                worker.stop()
        assert owner.control_store.get_initial_execution_intent(key).job_id == intent.job_id
        assert owner.control_store.get_initial_execution_intent(key).state == "bound"
    if actual_point is not None:
        recovered = container.session_service.path_resolver.catalog_store.get_fork_source_capture(creation_key=key)
        assert recovered.state == "materialized"
        assert (recovered.snapshot_id, recovered.marker_sha256, recovered.captured_point) == (capture.snapshot_id, marker_hash, actual_point)
    admission = container.checkpointer.execution_admission(session_id, thread_id=record.child_thread_id, execution_id=intent.execution_binding_id)
    assert admission.job_id == intent.job_id
    assert b"task-recovery-later" not in container.checkpointer._storage.storage.jsonl_path(
        session_id, thread_id=record.child_thread_id,
    ).read_bytes()


async def test_child_task_uses_exact_caller_history_and_reports_to_caller(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry,
) -> None:
    case = source_case
    session_id, main, _ = await _completed_parent(case)
    parent = await _idle_child(case, deadlines, session_id, main, "task-parent-idle")
    sibling = await _idle_child(case, deadlines, session_id, main, "task-sibling-idle")
    for thread_id, marker in ((parent, "caller-only-history"), (sibling, "sibling-only-history"), (main, "main-later-history")):
        await case.plan(session_id, [{"content": marker + "-answer"}], thread_id=thread_id)
        accepted = await _send_thread(case, session_id, thread_id, marker + "-question")
        await _job(case, accepted["job_id"])
    case.control.arm_match("nested-task-child", "thread.runtime.acquired", {
        "session_id": session_id, "task_trigger": "seed",
    })
    await case.plan(session_id, [
        _tool_reply("task", {"description": "nested-task-private-seed", "context": {"mode": "last_completed_turn_fork"}}, "call_nested_task"),
        {"content": "nested-task-dispatched"}, {"content": "nested-task-report-ack"},
    ], thread_id=parent)
    deadline = deadlines.for_operation(target=parent, operation_key="nested-model-task")
    accepted = await _send_thread(case, session_id, parent, "nested-parent-inflight")
    event = await deadline.wait(asyncio.to_thread(case.control.acknowledged_match, "nested-task-child"), "nested child admitted")
    deadline.complete()
    child = event["details"]["thread_id"]
    try:
        child_call, = await case.plan(session_id, [{"content": "nested-task-result"}], thread_id=child)
    finally:
        control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": "nested-task-child",
        })
    await _job(case, accepted["job_id"])
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id) as owner:
        intent, = owner.control_store.list_initial_execution_intents()
        record = owner.control_store.get_thread_creation_record(intent.creation_idempotency_key)
        assert not owner.control_store.list_team_memberships()
    await _job(case, intent.job_id)
    await _wait_until(lambda: _completed_delegated_result(case, session_id, parent, record.delegation_id))
    wire = _wire_text(case.request(child_call)["messages"])
    for marker in ("caller-only-history-question", "caller-only-history-answer", "nested-task-private-seed"):
        assert marker in wire
    for marker in ("sibling-only-history", "main-later-history", "nested-parent-inflight", "call_nested_task"):
        assert marker not in wire
    assert record.delegating_thread_id == parent
    assert json.loads(record.request_intent_json)["source_thread_id"] == parent
    for thread_id in (main, sibling):
        assert case.container.runtime_source_dispatcher.background_result_receipt(
            session_id, thread_id, idempotency_key=f"subagent-result:{record.delegation_id}",
        ) is None


@pytest.mark.parametrize("phase", ["materialized_error", "publish_error", "delete_live", "delete_abandoned"])
async def test_task_context_abort_and_session_deletion_use_original_owner(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    case, container = source_case, source_case.container
    session_id, parent, parent_job = await _completed_parent(case)
    model_binding = _parent_model_binding(case, session_id, parent, parent_job)
    factory = container.thread_initial_execution_service._factory
    resolver = container.session_service.path_resolver
    monkeypatch.setattr(container.session_subagent_service, "_bind_owner", AsyncMock())
    original_materialize = container.session_context_fork_service._materialize
    prepared, release = asyncio.Event(), asyncio.Event()
    key_holder = []

    async def materialize_then_interrupt(*args, **kwargs):
        await original_materialize(*args, **kwargs)
        key_holder.append(kwargs["child"].thread_creation_idempotency_key)
        prepared.set()
        if phase == "materialized_error":
            raise RuntimeError("injected task materialization error")
        if phase == "delete_abandoned":
            raise asyncio.CancelledError("injected task owner interruption")
        if phase == "delete_live":
            await release.wait()

    def reject_publish(*_args, **_kwargs):
        raise RuntimeError("injected task publication error")

    monkeypatch.setattr(container.session_context_fork_service, "_materialize", materialize_then_interrupt)
    if phase == "publish_error":
        monkeypatch.setattr(SessionControlStore, "publish_thread_creation_record", reject_publish)
    deadline = deadlines.for_operation(target=session_id, operation_key="task-abort")

    async def delegate():
        with _seed_trace({"gateway_id": case.gateway_id, "request_id": None}, model_binding=model_binding):
            return await container.session_subagent_service.delegate(
                parent_session_id=session_id, parent_thread_id=parent, parent_agent_id="default",
                parent_job_id=parent_job, parent_tool_call_id="task-abort-call",
                description="task-abort-seed", subagent_type="general-purpose", context=TypeAdapter(SessionTaskContext).validate_python({
                    "mode": "view_prefix_fork", "item_id": _first_response_item(case, session_id, parent),
                }),
            )

    source_bytes = container.checkpointer._storage.storage.jsonl_path(session_id, thread_id=parent).read_bytes()
    creation = asyncio.create_task(delegate())
    deleting = None
    with factory.for_owner_session(session_id) as owner:
        try:
            if phase == "delete_live":
                await deadline.wait(prepared.wait(), "materialized task holder")
                deleting = asyncio.create_task(resolver.delete_subtree(idempotency_key="delete-task-owner", root_node_id=session_id))
                await _wait_until(lambda: resolver.catalog_store.get_node(session_id).state == "deleting")
                assert not deleting.done()
                release.set()
                with pytest.raises(SessionDeletionPendingError):
                    await deadline.wait(creation, "task refuses deleting owner")
            elif phase == "delete_abandoned":
                with pytest.raises(asyncio.CancelledError):
                    await deadline.wait(creation, "abandoned task")
                deleting = asyncio.create_task(resolver.delete_subtree(idempotency_key="delete-task-owner", root_node_id=session_id))
            else:
                with pytest.raises(RuntimeError) as failure:
                    await deadline.wait(creation, "task abort")
                if phase == "materialized_error":
                    assert str(failure.value) == "injected task materialization error"
                else:
                    assert "stage=publish" in str(failure.value)
                    assert str(failure.value.__cause__) == "injected task publication error"
                assert container.checkpointer._storage.storage.jsonl_path(session_id, thread_id=parent).read_bytes() == source_bytes
            if deleting is not None:
                result = await deadline.wait(deleting, "delete task owner session")
                assert result.record_state == "completed"
            key, = key_holder
            record = owner.control_store.get_thread_creation_record(key)
            assert record.state == "aborted"
            assert not owner.control_store.list_team_memberships()
            assert not owner.control_store.list_initial_execution_intents()
            assert not owner.control_store.list_child_thread_rows()
            capture = resolver.catalog_store.get_fork_source_capture(creation_key=key)
            assert capture.state == "aborted" and capture.target_thread_id == record.child_thread_id
            deadline.complete()
            topology = resolver.catalog_store.read_nodes_snapshot()
            assert not container.session_context_fork_service.has_pending_work(session_id, record.child_thread_id)
            assert resolver.catalog_store.read_nodes_snapshot() == topology
            assert owner.control_store.get_thread_creation_record(key) == record
            assert resolver.catalog_store.get_fork_source_capture(creation_key=key) == capture
            assert not owner.control_store.list_initial_execution_intents()
            assert not owner.control_store.list_child_thread_rows()
        finally:
            release.set()
            for task in (creation, deleting):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (creation, deleting) if task is not None), return_exceptions=True)
            # 创建已经持久中止时，释放 watchdog 才能保留原断言错误；未知状态仍由原期限终结。
            if key_holder and owner.control_store.get_thread_creation_record(key_holder[0]).state == "aborted" and (
                deleting is None or deleting.done()
            ):
                deadline.complete()
