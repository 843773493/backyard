"""真实冻结预算与稳定 sink/source 提交在没有下一请求时触发后台准备。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from langchain_core.messages import AIMessage, AIMessageChunk

from app.agents.providers.request_budget import estimate_wire_input
from app.core.model_delta_context import (
    AgentToolExecutionCallbackHandler,
    model_tool_invocation_scope,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    source_content_hash,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)
from app.services.orchestration.agent_execution_service import AgentExecutionService
from app.services.orchestration.execution_step.stream_bindings import CanonicalItemSink
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    compaction_runtime_case as compaction_runtime_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    generation_case as generation_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    model_preparation_case as model_preparation_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    production_context as production_context,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    registry_db as registry_db,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    summary_model as summary_model,  # noqa: PLC0414
)

pytestmark = [
    pytest.mark.parametrize("registry_db", ["protected"], indirect=True),
    pytest.mark.parametrize("summary_model", [("basic-text", "chat_completions", "openai", "/chat/completions")], indirect=True),
]


@pytest.fixture
async def observation_case(model_preparation_case):
    execution, incoming, model, tokens, enabled, compactor, registry, connection, controller, session, thread = model_preparation_case
    owner = MutationIntentOwner(session, thread)
    scope = LifetimeScope("stable-context-observation")
    compactor.bind_observation(owner, scope)
    enabled[0] = True
    model.profile = {**model.profile, "max_input_tokens": int(tokens / 0.70)}
    with execution.graph_request_scope():
        baseline = await execution._aprepare(incoming("observation-baseline"))
    assert registry.list_handles(session) == []
    service = AgentExecutionService.__new__(AgentExecutionService)
    service._dependency_provider = SimpleNamespace(get_summarization_compactor=lambda: compactor)
    service._committed_item_observer = Mock()
    service._background_mailbox = SimpleNamespace(acknowledge_tool_results=Mock())
    sink = CanonicalItemSink(execution._checkpointer, session_id=session, thread_id=thread, checkpoint_ns="",
                             committed_item_observer=service._acknowledge_tool_results)
    try:
        yield execution, incoming, compactor, registry, connection, controller, owner, scope, sink, baseline, enabled
    finally:
        await scope.close()


async def _settle_observation(compactor, owner):
    async with asyncio.timeout(10):
        while True:
            scope = compactor._preparation_scopes[owner]
            if scope.stable.task is None or scope.stable.dirty and scope.stable.task.done():
                await asyncio.sleep(0)
                continue
            await scope.stable.task
            if not scope.stable.dirty:
                return


@pytest.mark.asyncio
@pytest.mark.parametrize("blocks", [1, 230])
async def test_real_stable_reply_sink_starts_one_candidate_without_next_request(observation_case, blocks):
    execution, incoming, compactor, registry, connection, controller, owner, scope, sink, baseline, _enabled = observation_case
    admission = execution._request_preparation(incoming("reply-identity")).admission
    before = connection.execute("SELECT COUNT(*) FROM context_assemblies WHERE execution_id=?", (admission.execution_id,)).fetchone()
    items = LangChainMessageCodec().items_for_message(
        AIMessage(content=[{"type": "text", "text": "稳定回复正文带来新的上下文开销。" * (1600 // blocks + 1)}
                           for _ in range(blocks)], id="stable-observed-reply"),
        item_sequence=1, message_id="stable-observed-reply", turn_id=admission.turn_id,
        execution_id=admission.execution_id, timestamp=datetime.now(UTC).isoformat(),
    )
    assert len(items) >= blocks
    await sink.append(items)
    for _ in range(100):
        compactor.observe_committed(owner)
    await _settle_observation(compactor, owner)
    handles = registry.list_handles(owner.session_id)
    assert len(handles) == 1
    async with asyncio.timeout(30):
        frozen, _result = await compactor.wait(handles[0])
    assert controller.transport.hit_counts == {0: 1}
    assert connection.execute("SELECT applied_view_id FROM context_compaction_candidates WHERE candidate_id=?", (frozen.candidate_id,)).fetchone() == (None,)
    assert connection.execute("SELECT COUNT(*) FROM context_assemblies WHERE execution_id=?", (admission.execution_id,)).fetchone() == before
    assert compactor._preparation_scopes[owner].stable.budget.estimate.known_tokens > estimate_wire_input(baseline["wire_request"]).known_tokens
    await scope.close()
    compactor.observe_committed(owner)
    assert owner not in compactor._preparation_scopes


@pytest.mark.asyncio
async def test_real_tool_result_commit_crosses_threshold_without_next_request(observation_case):
    execution, incoming, compactor, registry, connection, controller, owner, _scope, sink, baseline, _enabled = observation_case
    admission = execution._request_preparation(incoming("tool-observation")).admission
    before = connection.execute("SELECT COUNT(*) FROM context_assemblies WHERE execution_id=?", (admission.execution_id,)).fetchone()

    async def register(model_call_id, attempt, provider):
        execution._checkpointer.register_model_call(
            owner.session_id, thread_id=owner.thread_id, execution_id=admission.execution_id,
            model_call_id=model_call_id, attempt=attempt, provider=provider, assembly_id=baseline["assembly_id"],
        )
        return admission.execution_id

    runtime = MessageStreamRuntime(
        None, canonical_item_sink=sink.append, tool_result_sink=sink.complete_tool_result,
        canonical_turn_id=admission.turn_id, model_call_registrar=register,
    )
    model_call_id = baseline["snapshot"].model_call_id
    await runtime.start_model(model_call_id, "stable-observation-provider")
    await runtime.accept_message_chunk(AIMessageChunk(content="", tool_call_chunks=[{
        "index": 0, "id": "stable-tool", "name": "read_file", "args": '{"path":"README.md"}',
    }]))
    assert registry.list_handles(owner.session_id) == []
    await runtime.finish_model()
    await _settle_observation(compactor, owner)
    assert registry.list_handles(owner.session_id) == []
    timing = AgentToolExecutionCallbackHandler(runtime)
    with model_tool_invocation_scope(model_call_id, "stable-tool"):
        timing.on_tool_start(run_id="stable-tool-attempt", tool_call_id="stable-tool")
    binding = await runtime.tool_binding_for_callback("stable-tool-attempt")
    await runtime.start_tool(tool_execution_id="stable-tool-attempt", tool_call_id=binding.tool_call_id,
                             tool_name="read_file", started_at=binding.started_at)
    timing.on_tool_end(run_id="stable-tool-attempt")
    await runtime.complete_tool(tool_execution_id="stable-tool-attempt", tool_call_id=binding.tool_call_id,
                                tool_name="read_file", status="succeeded", result="稳定工具正文新增上下文开销。" * 1600)
    await _settle_observation(compactor, owner)
    handles = registry.list_handles(owner.session_id)
    assert len(handles) == 1
    async with asyncio.timeout(30):
        frozen, _result = await compactor.wait(handles[0])
    assert controller.transport.hit_counts == {0: 1}
    assert connection.execute("SELECT applied_view_id FROM context_compaction_candidates WHERE candidate_id=?", (frozen.candidate_id,)).fetchone() == (None,)
    assert connection.execute("SELECT COUNT(*) FROM context_assemblies WHERE execution_id=?", (admission.execution_id,)).fetchone() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("source_id", ["instruction:R01", "instruction:tail"])
async def test_source_acceptance_reassesses_original_compiler_without_seal_or_consumption(observation_case, production_context, monkeypatch, source_id):
    execution, incoming, compactor, registry, connection, controller, owner, _scope, _sink, baseline, enabled = observation_case
    manager = production_context[4]
    manager._lifecycle_event_sink = lambda event: compactor.invalidate_observation(owner) if event.kind == "reconcile" else None
    if source_id == "instruction:tail":
        manager.register(ContextSourceDescriptor(
            source_id=source_id, source_kind="agent_instructions", name="尾部来源",
            description="尾部来源", internal_locator="instruction-producer://tail", root_placement="tail_only",
        ), tracking_status="tracked")
        manager.observe(source_id, "基础规则第一版", revision="instructions:1")
        await _settle_observation(compactor, owner)
    controller.ensure_installed()
    requests = []
    original_request = controller.transport.handle_async_request

    async def capture_request(request):
        requests.append(json.loads(request.content))
        return await original_request(request)

    monkeypatch.setattr(controller.transport, "handle_async_request", capture_request)
    projections = []
    original_reassess = compactor._preparation_scopes[owner].stable.reassess

    def capture_readonly(items):
        observed = original_reassess(items)
        projections.append(observed[0].wire_request)
        return observed

    compactor._preparation_scopes[owner].stable.reassess = capture_readonly
    original_execution = baseline["snapshot"].execution_id
    before = connection.execute("SELECT COUNT(*) FROM context_assemblies WHERE execution_id=?", (original_execution,)).fetchone()
    manager.observe(source_id, "来源稳定更新后的完整规则。\n" * 2500, revision=source_content_hash("来源稳定更新后的完整规则。\n" * 2500))
    pending = manager.read_sources()
    states = execution._checkpointer.load_context_source_control_states(manager._owner)
    await _settle_observation(compactor, owner)
    assert manager.read_sources() == pending
    assert execution._checkpointer.load_context_source_control_states(manager._owner) == states
    assert connection.execute("SELECT COUNT(*) FROM context_assemblies WHERE execution_id=?", (original_execution,)).fetchone() == before
    handles = registry.list_handles(owner.session_id)
    assert len(handles) == 1
    async with asyncio.timeout(30):
        frozen, _result = await compactor.wait(handles[0])
    assert controller.transport.hit_counts == {0: 1}
    assert "来源稳定更新后的完整规则。" in json.dumps(requests, ensure_ascii=False)
    # 来源回到已提交基准后必须整体重评，不能继续单向累加旧来源预算。
    large = compactor._preparation_scopes[owner].stable.budget.estimate.known_tokens
    manager.observe(source_id, "基础规则第一版", revision="instructions:1")
    await asyncio.sleep(0)
    await _settle_observation(compactor, owner)
    assert compactor._preparation_scopes[owner].stable.budget.estimate.known_tokens < large
    manager.observe(source_id, "来源稳定更新后的完整规则。\n" * 2500, revision=source_content_hash("来源稳定更新后的完整规则。\n" * 2500))
    await _settle_observation(compactor, owner)
    # 本断言只比较同一冻结 compiler 的只读重评与真实 seal。自动采用另由
    # preparation/Web07 验证；此处排除 ready 摘要替换请求语义的干扰。
    enabled[0] = False
    actual_request = incoming("actual-after-source-observation")
    actual_request.model.profile = {**actual_request.model.profile, "max_input_tokens": 100000}
    with execution.graph_request_scope():
        actual = await execution._aprepare(actual_request)
    assert actual["wire_request"] == projections[-1]
    assert connection.execute(
        "SELECT applied_view_id FROM context_compaction_candidates WHERE candidate_id=?",
        (frozen.candidate_id,),
    ).fetchone() == (None,)
    before_disabled = connection.execute("SELECT candidate_id, task_id FROM context_compaction_candidates ORDER BY candidate_id").fetchall()
    manager.observe(source_id, "自动压缩关闭后的新来源。" * 2500, revision=source_content_hash("自动压缩关闭后的新来源。" * 2500))
    await asyncio.sleep(0)
    assert compactor._preparation_scopes[owner].stable.task is None
    assert connection.execute("SELECT candidate_id, task_id FROM context_compaction_candidates ORDER BY candidate_id").fetchall() == before_disabled
    assert controller.transport.hit_counts == {0: 1}


@pytest.mark.asyncio
async def test_active_tail_prepares_before_delayed_commit(observation_case, monkeypatch):
    """磁盘仍是 70% 时，已接纳的 95% 输入须能启动对已提交前缀的摘要。"""
    from threading import Event

    execution, incoming, compactor, registry, connection, controller, owner, _scope, sink, *_ = observation_case
    saver = execution._checkpointer
    admission = execution._request_preparation(incoming("delayed-reply")).admission
    disk_read = Mock(side_effect=AssertionError("活动尾部不应重新读取磁盘"))
    monkeypatch.setattr(saver._storage.compactions, "observation_increment", disk_read)
    async with saver.execution_connections(owner.session_id, owner.thread_id):
        with execution.graph_request_scope():
            await execution._aprepare(incoming("active-observation"))
        stable = compactor._preparation_scopes[owner].stable
        assert stable.budget.input_fraction == pytest.approx(0.70, abs=0.01)
        capacity = stable.budget.capacity.input_budget_tokens
        items = LangChainMessageCodec().items_for_message(
            AIMessage(content="x" * capacity, id="delayed-reply"),
            item_sequence=1, message_id="delayed-reply", turn_id=admission.turn_id,
            execution_id=admission.execution_id, timestamp=datetime.now(UTC).isoformat(),
        )
        blocked = Event()
        queue = saver.active_writes()
        before = connection.execute("SELECT MAX(item_sequence) FROM item_catalog").fetchone()[0]
        try:
            await queue.submit(lambda: blocked.wait(20), retained=())
            await sink.append(items)
            await _settle_observation(compactor, owner)
            assert stable.budget.input_fraction == pytest.approx(0.95, abs=0.01)
            assert connection.execute("SELECT MAX(item_sequence) FROM item_catalog").fetchone() == (before,)
            handle, = registry.list_handles(owner.session_id)
        finally:
            blocked.set()
        await queue.flush()
        await asyncio.sleep(0)
        await _settle_observation(compactor, owner)
        assert stable.budget.input_fraction == pytest.approx(0.95, abs=0.01)
        disk_read.assert_not_called()
        frozen, _ = await compactor.wait(handle)
        assert all(ref.ref_id != items[0].item_id for ref in frozen.refs)
        assert controller.transport.hit_counts == {0: 1}


def _exit_at_adoption(sessions, session, thread, execution, candidate, phase):
    """在真实写入器已完成摘要、切点和采用回执写入时切断进程。"""
    import os
    from unittest.mock import patch

    from app.core.checkpoint_config import build_checkpoint_config
    from app.core.execution_admission_context import execution_admission_scope
    from app.core.session_thread_context import session_thread_owner_scope
    from app.domain.itemized.compaction import ApplyCompactionCandidateIntent
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )
    from tests.support.session_catalog_owner import fixture_catalog_scope

    with fixture_catalog_scope(), RolloutCheckpointSaver(sessions) as saver:
        storage = saver._storage.storage
        storage.initialize(session, thread_id=thread)
        admission = saver.execution_admission(session, thread_id=thread, execution_id=execution)
        ready = saver._storage.compactions.latest_ready(session, thread)
        assert ready.frozen.candidate_id == candidate
        with storage.read_connection(session, thread) as connection:
            view, checkpoint = connection.execute(
                "SELECT head_view_id,head_checkpoint_id FROM branches WHERE status='active'",
            ).fetchone()
        commit = storage._commit_connection

        def interrupt(connection):
            assert connection.in_transaction
            assert connection.execute(
                "SELECT 1 FROM context_compaction_candidates c JOIN branches b ON b.head_view_id=c.applied_view_id "
                "WHERE c.candidate_id=? AND b.status='active'", (candidate,),
            ).fetchone()
            if phase == "before":
                os._exit(81)
            commit(connection)
            assert not connection.in_transaction
            os._exit(82)

        with (
            session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
            execution_admission_scope(admission, langgraph_thread_id=thread),
            patch.object(storage, "_commit_connection", interrupt),
        ):
            saver.adopt_candidate(
                build_checkpoint_config(thread, checkpoint_id=checkpoint), ApplyCompactionCandidateIntent(ready.frozen, view),
            )


@pytest.mark.asyncio
async def test_recover_adoption_across_two_process_exits_without_observer(observation_case):
    import subprocess
    import sys

    from app.core.checkpoint_config import build_checkpoint_config
    from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
        checkpoint_messages,
    )
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )

    execution, incoming, compactor, registry, connection, controller, owner, scope, *_ = observation_case
    session, thread = owner.session_id, owner.thread_id
    saver = execution._checkpointer
    storage = saver._storage.storage
    admission = execution._request_preparation(incoming("adoption-exit")).admission
    stable = compactor._preparation_scopes[owner].stable
    handle = await compactor.request(owner, agent_id=stable.agent_id, model_plan=stable.model_plan)
    frozen, result = await compactor.wait(handle)
    tail = LangChainMessageCodec().items_for_message(
        AIMessage(content="冻结后另加的尾部", id="after-freeze"), item_sequence=1, message_id="after-freeze",
        turn_id=admission.turn_id, execution_id=admission.execution_id, timestamp=datetime.now(UTC).isoformat(),
    )
    saver.append_items(session, tail, thread_id=thread)
    # 丢掉未处理的通知，冷启动只能凭原业务提交恢复。
    compactor.observe_committed(owner)
    assert stable.dirty
    await scope.close()
    assert owner not in compactor._preparation_scopes and stable.observed_sequence < connection.execute(
        "SELECT item_sequence FROM item_catalog WHERE item_id=?", (tail[0].item_id,),
    ).fetchone()[0]
    head = "SELECT head_view_id,head_checkpoint_id FROM branches WHERE status='active'"
    original = connection.execute(head).fetchone()
    path = storage.jsonl_path(session, thread_id=thread)
    prefix = path.read_bytes()
    summary_id = f"item-summary-{frozen.candidate_id}"
    for phase, code in (("before", 81), ("after", 82)):
        child = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", f"import sys; from {__name__} import _exit_at_adoption; _exit_at_adoption(*sys.argv[1:])",
             str(storage.sessions_dir), session, thread, admission.execution_id, frozen.candidate_id, phase],
            capture_output=True, text=True, timeout=40, check=False,
        )
        assert child.returncode == code, child.stdout + child.stderr
        assert json.loads(path.read_bytes()[len(prefix):])["item_id"] == summary_id
        with RolloutCheckpointSaver(storage.sessions_dir) as cold:
            cold._storage.storage.initialize(session, thread_id=thread)
            candidates = cold._storage.compactions
            assert candidates.read_result(session, thread, frozen.candidate_id) == result
            if phase == "before":
                assert path.read_bytes() == prefix
                assert connection.execute(head).fetchone() == original
                assert candidates.latest_ready(session, thread).frozen == frozen
                assert not connection.execute("SELECT 1 FROM compaction_history_ranges").fetchone()
                continue
            assert candidates.latest_ready(session, thread) is None
            restored = cold.get_tuple(build_checkpoint_config(thread))
            summary, goal, appended = checkpoint_messages(cold, restored)
            assert result.text in summary.content
            assert [goal.content, appended.content] == ["保留新的最终目标", "冻结后另加的尾部"]
            assert connection.execute(
                "SELECT applied_view_id,applied_summary_item_id FROM context_compaction_candidates WHERE candidate_id=?",
                (frozen.candidate_id,),
            ).fetchone() == (connection.execute(head).fetchone()[0], summary_id)
            assert connection.execute("SELECT COUNT(*) FROM compaction_history_ranges").fetchone() == (len(frozen.refs),)
    assert registry.get_handle(session, handle.task_id).status == "completed"
    assert controller.transport.hit_counts == {0: 1}
