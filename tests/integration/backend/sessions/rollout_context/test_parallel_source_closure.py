"""真实并行 Skill 工具与团队发布必须在完整结果组之后进入模型上下文。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from functools import wraps

import pytest

from app.agents import agent_factory
from app.agents.model_call_execution import ModelCallExecution
from app.agents.tool_invocation_context import ToolInvocationContextMiddleware
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.session import SessionForkCreationKind
from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
from app.services.business.resource_derivations.team import (
    team_facet_id,
)
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal import preparation
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    flush_execution_writes,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.activation_context import (
    sealed_resource_source_ids,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_history.reader import RolloutHistoryReader
from app.services.orchestration.execution_step.stream_bindings import CanonicalItemSink
from configs.runtime import read_jsonc_object
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    _fork_request,
    _production_fork_context,
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    RuntimeCase,
    _complete_job,
    _session,
    _start_job,
    gateway_skill_publication,
    runner_case,
    runner_compaction_gateway_context,
    runner_gateway_context,
    runtime_case,
)
from tests.support.rollout.request_snapshots import read_retained_request_snapshots

pytestmark = pytest.mark.usefixtures("bundled_workspace_team")


__all__ = ["gateway_skill_publication", "runner_case", "runner_compaction_gateway_context",
           "runner_gateway_context", "runtime_case"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("creation_kind", "confirmed", "failed_prefix"), [
    ("new_session_main", True, False), ("new_child_thread", True, False),
    ("new_session_main", False, False), ("new_session_main", False, True),
])
async def test_fork_keeps_confirmed_team_history_without_membership(
    runtime_case: RuntimeCase, creation_kind: SessionForkCreationKind,
    confirmed: bool, failed_prefix: bool, monkeypatch: pytest.MonkeyPatch,
    runner_compaction_gateway_context: None, gateway_skill_publication,
) -> None:
    case = runtime_case
    container = case.runner.container
    session, thread = await _session(case.runner)
    boards = [await container.team_service.create_team(
        requester_session_id=session, requester_thread_id=thread, name=name,
    ) for name in ("原团队甲", "原团队乙")]
    await container.team_plugin.fanout.reconcile(session)
    await _complete_job(case, session, thread, timeout_seconds=25)
    original = case.model_dispatches[-1].snapshot
    assert sum(c.source_kind == "team_state" for c in original.contributions) == 4
    storage = case.runner.saver._storage.storage
    with storage.write_connection(session, thread) as connection:
        # 旧版本没有实际接收回执，成功终态也不能推断为已接收。
        assert connection.execute(
            "SELECT provider_received FROM model_calls WHERE assembly_id=?", (original.assembly_id,),
        ).fetchall() == [(1,)]
        if not confirmed:
            connection.execute("UPDATE model_calls SET provider_received=NULL WHERE assembly_id=?", (original.assembly_id,))
    fork = await container.session_context_fork_service.fork(await _fork_request(
        _production_fork_context(container), session, thread_id=thread, creation_kind=creation_kind,
    ))
    target = fork.session.session_id, fork.thread_id
    with storage.read_connection(*target) as connection:
        assert connection.execute(
            "SELECT provider_received FROM model_calls WHERE assembly_id=?", (original.assembly_id,),
        ).fetchall() == [(1 if confirmed else None,)]
    if failed_prefix:
        # 注入旧组装遗漏，仍须在传输前拒绝，且后续不沿用失败请求的私有内容。
        with monkeypatch.context() as patch:
            patch.setattr(preparation, "contributed_resource_ids", lambda *_: frozenset())
            failed = await _start_job(case.runner, "user", *target)
            await asyncio.wait_for(asyncio.shield(failed.task), 25)
        assert failed.status == JobStatus.failed and "resource-source-withdrawn" in failed.error_message
        assert len(case.model_requests) == 1
        previous = read_retained_request_snapshots(case.runner.saver._storage, *target)[-1]
        assert sum(c.source_kind == "team_state" for c in previous.contributions) == 4
    for iteration in range(4 if creation_kind == "new_child_thread" else 2):
        if iteration == 2:
            # 再次 Fork 已经结清的历史，保留旧说明，不重新读取已停用的资源。
            fork = await container.session_context_fork_service.fork(await _fork_request(
                _production_fork_context(container), target[0], thread_id=target[1], creation_kind="new_session_main",
            ))
            target = fork.session.session_id, fork.thread_id
        await _complete_job(case, *target, timeout_seconds=25)
        assert len(case.model_requests) == iteration + 2
        wire = json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
        assert wire.count("真实准入输入") == iteration + 2 + int(failed_prefix)
        assert all((board.team_id in wire) == confirmed for board in boards)
        assert wire.count("此来源已停止生效") == (4 if confirmed else 0)
        snapshot = case.model_dispatches[-1].snapshot
        if failed_prefix:
            assert snapshot.seal_binding.prefix.state.epoch.reason.value == "initial"
            assert snapshot.seal_binding.previous_assembly_id != previous.assembly_id
        assert not sealed_resource_source_ids(snapshot, frozenset({"team_state"}))
        assert not container.team_plugin.fanout.capture_sources(*target).snapshots


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True], ids=["first-send", "retry"])
async def test_team_disable_rechecks_sealed_resource_at_transport(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch, retry: bool,
) -> None:
    case = runtime_case
    container = case.runner.container
    lifecycle = container.team_lifecycle
    session_id, thread_id = await _session(case.runner)
    await container.team_service.create_team(
        requester_session_id=session_id, requester_thread_id=thread_id, name="封存后停用",
    )
    await container.team_plugin.fanout.reconcile(session_id)
    entered, release = asyncio.Event(), asyncio.Event()
    invoke = ModelCallExecution._ainvoke

    async def before_dispatch(owner, prepared, *args, **kwargs):
        if not entered.is_set():
            assert any(source.source_kind == "team_state" for source in prepared["snapshot"].contributions)
            entered.set()
            await release.wait()
        return await invoke(owner, prepared, *args, **kwargs)

    async def after_dispatch():
        entered.set()
        await release.wait()
        raise TimeoutError("模拟上游返回前传输超时")

    if retry:
        case.before_model_reply = after_dispatch
    else:
        monkeypatch.setattr(ModelCallExecution, "_ainvoke", before_dispatch)
    job = await _start_job(case.runner, "封存和派发之间停用", session_id, thread_id)
    assert job.task is not None
    try:
        await asyncio.wait_for(entered.wait(), 20)
        old_snapshot, = read_retained_request_snapshots(case.runner.saver._storage, session_id, thread_id)
        with container.config_service.publication_lock:
            lifecycle.publish(lifecycle.binding.model_copy(update={"enabled": False}))
        assert lifecycle.ready is None
        await asyncio.wait_for(asyncio.shield(lifecycle._transition), 20)
    finally:
        release.set()
    await asyncio.wait_for(asyncio.shield(job.task), 25)
    # 已送达的请求不得在撤权后原样重试。首次发送前失效则沿同一执行重新准备。
    assert len(case.model_requests) == 1
    delivered, = case.model_dispatches
    wire = json.dumps(case.model_requests[0]["messages"], ensure_ascii=False)
    if retry:
        assert job.status == JobStatus.failed and "resource-source-withdrawn" in job.error_message
        assert delivered.snapshot.assembly_id == old_snapshot.assembly_id
        assert "封存后停用" in wire
    else:
        assert job.status == JobStatus.completed
        assert delivered.snapshot.assembly_id != old_snapshot.assembly_id
        assert delivered.snapshot.execution_id == old_snapshot.execution_id
        assert not any(source.source_kind == "team_state" for source in delivered.snapshot.contributions)
        assert "封存后停用" not in wire
    sealed = case.runner.saver.get_context_assembly(session_id, thread_id, assembly_id=old_snapshot.assembly_id)
    assert sealed.to_dict() == old_snapshot.to_dict()

    case.before_model_reply = None
    next_job = await _start_job(case.runner, "普通用户继续发送", session_id, thread_id)
    await asyncio.wait_for(asyncio.shield(next_job.task), 25)
    assert next_job.status == JobStatus.completed
    assert len(case.model_requests) == 2
    if not retry:
        assert "封存后停用" not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)


@pytest.mark.asyncio
async def test_parallel_skill_and_team_sources_wait_for_all_paired_results(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = runtime_case
    container, saver = case.runner.container, case.runner.saver
    # 使用正常配置发布入口选择 model_call 边界，不替换 coordinator 或来源 owner。
    config_path = case.runner.workspace / ".bkyd" / "workspace.jsonc"
    config = read_jsonc_object(config_path)
    workspace = config["settings"]["workspace"]
    activation = workspace.setdefault("context", {}).setdefault("resource_activation", {})
    activation.setdefault("overrides", {})["team_state"] = "model_call"
    config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    assert await container.config_service.reload(idempotency_key="parallel-source-boundary")
    session, thread = await _session(case.runner)
    board = await container.team_service.create_team(
        requester_session_id=session, requester_thread_id=thread, name="并行调用团队",
    )
    await container.team_plugin.fanout.reconcile(session)
    names = ("parallel-first", "parallel-second")
    bodies = ("第一份冻结 Skill 正文 Ω", "第二份冻结 Skill 正文 é")
    provider_ids = ("parallel-call-first", "parallel-call-second")
    for name, body in zip(names, bodies, strict=True):
        skill = case.runner.workspace / ".bkyd" / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(f"---\nname: {name}\ndescription: 并行来源闭包\n---\n{body}\n", encoding="utf-8")

    first_loaded, second_committed, release_first = (asyncio.Event() for _ in range(3))
    create_agent = agent_factory.create_model_call_agent
    complete_result = CanonicalItemSink.complete_tool_result

    def gate_first_tool(*args, **kwargs):
        context = next(
            middleware._context for middleware in kwargs["middleware"]
            if isinstance(middleware, ToolInvocationContextMiddleware)
        )
        tool = next(tool for tool in kwargs["tools"] if tool.name == "skill_load")
        body = tool.coroutine
        assert body is not None

        @wraps(body)
        async def invoke(*body_args, **body_kwargs):
            result = await body(*body_args, **body_kwargs)
            if context.require_tool_call_id() == provider_ids[0]:
                first_loaded.set()
                await release_first.wait()
            return result

        tool.coroutine = invoke
        return create_agent(*args, **kwargs)

    async def record_result(sink, completion):
        item = await complete_result(sink, completion)
        if completion.tool_call_id.endswith(":tool-call:" + provider_ids[1]):
            # 结果接纳可以领先于 SQLite 提交。这里只等已接纳的第二项，再核对物理顺序。
            await flush_execution_writes()
            second_committed.set()
        return item

    def model_reply(_payload):
        if len(case.model_requests) == 1:
            return [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                    {"index": index, "id": provider_id, "type": "function", "function": {
                        "name": "skill_load", "arguments": json.dumps({"name": name, "mode": "tracked"}),
                    }} for index, (provider_id, name) in enumerate(zip(provider_ids, names, strict=True))
                ]}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "完整结果之后继续"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    monkeypatch.setattr(agent_factory, "create_model_call_agent", gate_first_tool)
    monkeypatch.setattr(CanonicalItemSink, "complete_tool_result", record_result)
    case.response_chunks = model_reply
    job = await _start_job(case.runner, "user", session, thread)
    assert job.task is not None
    try:
        await asyncio.wait_for(first_loaded.wait(), 25)
        await asyncio.wait_for(second_committed.wait(), 10)
        manager = case.reactors[0]._context_sources
        owner = ContextSourceOwnerKey(session, thread)
        pending = manager.prepare_pending()
        assert pending is not None
        skill_deltas = [delta for delta in pending.deltas if delta.source_kind == "skill"]
        assert {delta.source_name for delta in skill_deltas} == set(names)
        controls = saver.load_context_source_control_states(owner)
        skill_controls = [state for state in controls if state.source_kind == "skill"]
        assert {state.name for state in skill_controls} == set(names)
        assert all(state.tracking_status == "tracked" and state.latest_revision is not None
                   and state.latest_visible_committed_revision is None for state in skill_controls)
        original_assemblies = tuple(assembly.to_dict() for assembly in read_retained_request_snapshots(saver._storage, session, thread))
        assert len(original_assemblies) == len(case.model_requests) == 1
        original_items = saver._storage.storage.read_items(session, thread)
        results = [item for item in original_items if item.semantic_kind == "tool_result"]
        assert len(results) == 1 and results[0].tool_call_id.endswith(":tool-call:" + provider_ids[1])
        task_source_id = team_facet_id(board.team_id, thread, "tasks")
        before_revision = next(snapshot.revision for snapshot in container.team_plugin.fanout.capture_sources(session, thread).snapshots
                               if snapshot.resource_id == task_source_id)
        initial_frames = case.model_dispatches[0].snapshot.seal_binding.prefix.state.frames
        assert any(ref.source_identity == task_source_id
                   and ref.source_revision == before_revision for frame in initial_frames for ref in frame.item_refs)

        task = await container.team_service.assign_task(
            requester_session_id=session, requester_thread_id=thread, team_id=board.team_id,
            assignee_thread_id=thread, title="未配对期间发布任务", description="只登记，不启动新执行",
            phase="review", cycle=1, depends_on_task_ids=[], start_assignee=False,
        )
        await container.team_plugin.fanout.reconcile(session)
        team_revision = next(snapshot.revision for snapshot in container.team_plugin.fanout.capture_sources(session, thread).snapshots
                               if snapshot.resource_id == task_source_id)
        assert team_revision != before_revision
        assert saver.load_context_source_control_states(owner) == controls
        assert manager.prepare_pending() == pending
        assert tuple(assembly.to_dict() for assembly in read_retained_request_snapshots(saver._storage, session, thread)) == original_assemblies
        assert saver._storage.storage.read_items(session, thread) == original_items
        assert len(case.model_requests) == 1 and not job.task.done()
        release_first.set()
        await asyncio.wait_for(asyncio.shield(job.task), 25)
    finally:
        release_first.set()
        if not job.task.done():
            job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)

    assert job.status == JobStatus.completed, job.error_message
    assert len(case.model_requests) == len(case.model_dispatches) == 2
    messages = case.model_requests[-1]["messages"]
    call_indexes = [index for index, message in enumerate(messages) if message.get("tool_calls")]
    assert len(call_indexes) == 1
    call_index = call_indexes[0]
    assert [call["id"] for call in messages[call_index]["tool_calls"]] == list(provider_ids)
    tool_results = messages[call_index + 1:call_index + 3]
    assert [message.get("role") for message in tool_results] == ["tool", "tool"]
    assert [message["tool_call_id"] for message in tool_results] == list(provider_ids)
    assert all(json.loads(message["content"])["result"]["status"] == "loaded" for message in tool_results)
    for marker in (*bodies, task.task.task_id):
        occurrences = [index for index, message in enumerate(messages)
                       if marker in json.dumps(message, ensure_ascii=False)]
        assert len(occurrences) == 1 and occurrences[0] > call_index + 2
    # 真实工具反序完成并物理提交；模型仍按原 calls 排序全部结果，再接来源。
    items = saver._storage.storage.read_items(session, thread)
    results = [item for item in items if item.semantic_kind == "tool_result"]
    streamed_results = [item for item in results if item.producer_ref["producer_kind"] == "tool"]
    model_call_id = case.model_dispatches[0].callback_model_call_id
    assert [item.tool_call_id for item in streamed_results] == [
        f"{model_call_id}:tool-call:{provider_id}" for provider_id in reversed(provider_ids)
    ]
    projection_results = [item for item in results if item.producer_ref["producer_kind"] == "provider"]
    assert [item.tool_call_id for item in projection_results] == list(provider_ids)
    assert len(results) == len(streamed_results) + len(projection_results) == 4
    # 开始／结果仍经真实工具执行入口提交；完成顺序不改变原调用顺序。
    evidence = [item.tool_execution for item in reversed(streamed_results)]
    assert all(value is not None and value.status == "completed" and value.outcome == "success"
               for value in evidence)
    assert max(datetime.fromisoformat(value.started_at) for value in evidence) < min(
        datetime.fromisoformat(value.execution_completed_at) for value in evidence)
    assert len({(value.session_id, value.thread_id, value.turn_stream_id) for value in evidence}) == 1
    cold = RolloutCheckpointSaver(case.runner.workspace / ".bkyd" / "sessions")
    history = RolloutHistoryReader(RolloutContextReader(cold._storage))
    summary = history.load(session, thread, TurnHistoryLoadRequest(include=["tool_summary"])).items[0]
    page = history.load(session, thread, TurnHistoryLoadRequest(
        turn_ids=[streamed_results[0].turn_id], include=["activity_outline"],
        source_view_id=summary.source_view_id, source_view_revision=summary.source_view_revision,
    ))
    calls = [part for part in page.items[0].response_items if part.kind == "tool_call"]
    assert [part.tool_call_id.rsplit(":tool-call:", 1)[-1] for part in calls] == list(provider_ids)
    assert [part.tool_execution.tool_attempt_id for part in calls] == [value.tool_attempt_id for value in evidence]
    assert all(part.arguments is None and part.result is None and part.text == "" for part in calls)
    assert all(part.tool_execution.execution_completed_at is not None for part in calls)
    final_snapshot = case.model_dispatches[-1].snapshot
    frames = final_snapshot.seal_binding.prefix.state.frames
    assert any(ref.source_identity == task_source_id
               and ref.source_revision == team_revision for frame in frames for ref in frame.item_refs)
    final_controls = saver.load_context_source_control_states(owner)
    final_skills = [state for state in final_controls if state.source_kind == "skill"]
    team_tasks, = (state for state in final_controls if state.source_id == task_source_id)
    assert team_tasks.tracking_status == "tracked"
    assert team_tasks.latest_visible_committed_revision == team_tasks.latest_revision == team_revision
    applied, = (receipt for receipt in final_snapshot.seal_binding.source_revisions
                if receipt.source_id == team_tasks.source_id)
    assert (applied.previous_revision, applied.revision) == (before_revision, team_revision)
    assert {state.name for state in final_skills} == set(names)
    for state in final_skills:
        assert state.latest_visible_committed_revision == state.latest_revision
        assert any(ref.source_identity == state.source_id
                   and ref.source_revision == state.latest_revision for frame in frames for ref in frame.item_refs)
    final_pending = manager.prepare_pending()
    assert final_pending is None or not any(delta.source_kind == "skill" for delta in final_pending.deltas)
    assert read_retained_request_snapshots(saver._storage, session, thread)[0].to_dict() == original_assemblies[0]

    frozen = saver.load_sealed_resource_activation(
        session, thread_id=thread, assembly_id=final_snapshot.assembly_id,
        model_call_id=final_snapshot.model_call_id,
    )
    # 扩展目录还承载产品自带工具。此场景只要求没有 MCP 服务成员。
    assert not any(member.member_kind == "mcp" for binding in frozen.bindings for member in binding.members)
    await case.tracker.close(session_id=session)
    assert case.compiled[0][2].state == "closed"
    after_close = container.team_plugin.fanout.capture_sources(session, thread)
    await container.team_service.assign_task(
        requester_session_id=session, requester_thread_id=thread, team_id=board.team_id,
        assignee_thread_id=thread, title="关闭运行代后发布任务", description="应只发布到现存的订阅",
        phase="review", cycle=1, depends_on_task_ids=[], start_assignee=False,
    )
    await container.team_plugin.fanout.reconcile(session)
    after_update = container.team_plugin.fanout.capture_sources(session, thread)
    assert after_update != after_close
    assert len(case.compiled) == 1
    assert read_retained_request_snapshots(saver._storage, session, thread)[0].to_dict() == original_assemblies[0]
