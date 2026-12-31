"""真实图生成的 Delta 状态通过正式 fork 后仍可独立冷恢复。"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Annotated, TypedDict, cast

import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.channels import DeltaChannel
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_identity import get_current_gateway_id
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.message import (
    MessageCreateRequest,
    MessageRunRequest,
    MessageSkillSelection,
    RunOptions,
)
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.job.service import JobService
from app.services.business.message_service import MessageService
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessagesDeltaChannel,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
    ContextSourceOwnerKey,
)
from app.services.orchestration.execution.model_call import ExecutionModelCallAdapter
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    _accept_user_execution,
    _execution_scope,
    start_model_call,
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    _checkpoint,
    _fork_request,
    _start_queued_turn,
    fork_context,
    fork_gateway_request_context,
    fork_provider_prepare,
    production_fork_container,
    tool_set,
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    RuntimeCase,
    runner_case,
    runtime_case,
)
from tests.support.api_helpers import new_message_operation_id
from tests.support.gateway_skill_sources import published_plugin_catalog
from tests.support.message_service import accept_queued_message

__all__ = [
    "fork_context",
    "fork_gateway_request_context",
    "fork_provider_prepare",
    "production_fork_container",
    "runner_case",
    "runtime_case",
    "start_model_call",
    "tool_set",
]


def _append(state, writes):
    return [*state, *(value for batch in writes for value in batch)]


class ForkMessageState(TypedDict):
    messages: Annotated[list[AnyMessage], MessagesDeltaChannel()]


class ForkDeltaState(ForkMessageState):
    events: Annotated[list[str], DeltaChannel(_append)]


def _graph(saver, admission=None, *, generic_delta=True, intermediate_steps=0):
    graph = StateGraph(ForkDeltaState if generic_delta else ForkMessageState)
    graph.add_node("first", lambda _: {"events": ["第一步"]} if generic_delta else {})

    def second(_):
        answer = AIMessage(id="fork-answer", content="图生成回答")
        if admission is not None:
            # 与产品执行相同，最终输出和终态先在唯一 owner 原子提交，再由图保存 checkpoint。
            ExecutionModelCallAdapter(checkpointer=saver, session_id=admission.session_id,
                                 thread_id=admission.thread_id, job_id=admission.job_id,
                                 checkpoint_ns="").converge_final_message(answer)
        return {"messages": [answer], **({"events": ["第二步"]} if generic_delta else {})}

    graph.add_node("second", second)
    graph.add_edge(START, "first")
    previous = "first"
    for index in range(intermediate_steps):
        name = f"intermediate_{index}"
        graph.add_node(name, lambda _: {"events": ["中间步骤"]})
        graph.add_edge(previous, name)
        previous = name
    graph.add_edge(previous, "second")
    graph.add_edge("second", END)
    return graph.compile(checkpointer=saver)


@pytest.mark.parametrize("mode", ["view_prefix_fork", "full_rollout_copy"])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("generic_delta", [False, True])
async def test_fork_keeps_generic_delta_parent_writes_and_excludes_seed_pending(
    fork_context, production_fork_container, start_model_call, mode, asynchronous, generic_delta,
):
    context = fork_context
    source = await context.sessions.create(SessionCreateRequest(title="Delta fork 源"))
    saver = context.saver
    thread = saver._storage.storage.main_thread_id(source.session_id)
    user = HumanMessage(id="delta-fork-user", content="生成增量历史")
    admission = _accept_user_execution(saver, source.session_id, thread, user, turn_id="delta-fork-turn")
    config = build_checkpoint_config(thread)
    with _execution_scope(admission):
        start_model_call(saver, admission, user)
        graph = _graph(saver, admission, generic_delta=generic_delta, intermediate_steps=10 if generic_delta else 0)
        inputs = {"messages": [user], **({"events": ["原输入"]} if generic_delta else {})}
        actual = await graph.ainvoke(inputs, config) if asynchronous else graph.invoke(inputs, config)
        frozen = saver.get_tuple(config)
        assert "events" not in frozen.checkpoint["channel_values"]
        if generic_delta:
            saver.put_writes(frozen.config, [("events", ["尚未应用的源写入"])], "unapplied-source", "unapplied-source")
            history = saver.get_delta_channel_history(config=frozen.config, channels=["events"])
            checkpoints = saver._storage.checkpoints
            assert checkpoints.retire_settled_checkpoint_runtime(source.session_id, thread) > 0
            with saver._storage.storage.read_connection(source.session_id, thread) as connection:
                assert connection.execute(
                    "SELECT 1 FROM checkpoints JOIN pending_writes USING(checkpoint_id) "
                    "LEFT JOIN checkpoint_runtime runtime USING(checkpoint_id) "
                    "WHERE runtime.checkpoint_id IS NULL AND channel='events' LIMIT 1",
                ).fetchone() == (1,)
            cold_source = RolloutCheckpointSaver(context.sessions.path_resolver.sessions_root)
            assert cold_source.get_delta_channel_history(config=frozen.config, channels=["events"]) == history
    # 关键 pending 状态由消息准入生成，fork 只复制历史，不接管来源待执行任务。
    messages = production_fork_container.message_service
    pending = await messages.prepare_user_input(
        source.session_id, MessageCreateRequest(content="只属于来源的排队任务"), thread_id=thread,
    )
    identity = production_fork_container.job_service.reserve_user_execution_identity()
    messages.accept_user_message(pending, execution_identity=identity, queue_input=ExecutionQueueInput(
        execution_binding=identity, message_id=pending.message_id, agent_id="default", model_plan_id="default",
        queue_dispatch_policy="after_execution", gateway_id=None, request_id=None, created_at=pending.created_at.isoformat(),
    ))
    assert [row.cursor.admission.job_id for row in saver.execution_queue_snapshot(source.session_id, thread).records] == [identity.job_id]
    guidance = await messages.prepare_user_input(
        source.session_id, MessageCreateRequest(content="只属于来源的待采用引导"), thread_id=thread,
    )
    operation_id = new_message_operation_id()
    receipt = messages.enqueue_composer_input(
        guidance, operation_id=operation_id, submission_hash="fork-source-only-guidance",
        delivery="start_or_steer_turn", agent_id="default", model_plan_id="default", gateway_id=None, request_id=None,
    )
    assert receipt.disposition == "pending_steering"
    request = await _fork_request(context, source.session_id, creation_kind="new_session_main", mode=mode)
    target = await context.forks.fork(request)
    assert saver.execution_queue_snapshot(target.session.session_id, target.thread_id).records == ()
    assert saver.composer_queue_receipt(target.session.session_id, target.thread_id, operation_id) is None
    assert saver.composer_queue_receipt(source.session_id, thread, operation_id) == receipt
    (source_pending,) = saver.execution_queue_snapshot(source.session_id, thread).records
    assert source_pending.cursor.admission.job_id == identity.job_id
    assert source_pending.phase == "queued" and source_pending.claim_generation == 0
    await context.sessions.path_resolver.delete_subtree(idempotency_key="delta-source-delete", root_node_id=source.session_id)
    cold = RolloutCheckpointSaver(context.sessions.path_resolver.sessions_root)
    owner = MutationIntentOwner(target.session.session_id, target.thread_id)
    with session_thread_owner_scope(owner, langgraph_thread_id=target.thread_id):
        target_config = build_checkpoint_config(target.thread_id)
        cold_graph = _graph(cold, generic_delta=generic_delta)
        restored = await cold_graph.aget_state(target_config) if asynchronous else cold_graph.get_state(target_config)
        if generic_delta:
            assert restored.values["events"] == actual["events"] == ["原输入", "第一步", *(["中间步骤"] * 10), "第二步"]
        # 未领取输入不进入执行上下文；full 复制历史也不能绕过首次领取边界。
        assert [(message.id, message.content) for message in restored.values["messages"]] == [
            (message.id, message.content) for message in actual["messages"]
        ]
        target_head = cold.get_tuple(target_config)
        if generic_delta:
            assert target_head.metadata["counters_since_delta_snapshot"]["events"] == frozen.metadata["counters_since_delta_snapshot"]["events"]
        assert "messages" not in target_head.metadata["counters_since_delta_snapshot"]
        index = cold._storage.storage.root(target.session.session_id, thread_id=target.thread_id) / "index.sqlite"
        with sqlite3.connect(index) as connection:
            pending_item_id = f"item-{pending.message_id}"
            pending_item = connection.execute(
                "SELECT item_id FROM item_catalog WHERE item_id=?", (pending_item_id,),
            ).fetchone()
            if mode == "full_rollout_copy":
                # 来源已删除后仍从目标原件读取，分别核验历史保留和活动上下文隔离。
                assert pending_item == (pending_item_id,)
                retained = cold._storage.storage._read_canonical_item_from_catalog(
                    connection, session_id=target.session.session_id, thread_id=target.thread_id,
                    checkpoint_ns="", item_id=pending_item_id,
                )
                assert retained.payload == pending.content
                assert retained.turn_id == identity.turn_id
                assert retained.producer_ref["producer_id"] == pending.message_id
            else:
                assert pending_item is None
            parent, = connection.execute("SELECT parent_checkpoint_id FROM checkpoints WHERE checkpoint_id=?", (target_head.config["configurable"]["checkpoint_id"],)).fetchone()
            assert parent == (frozen.parent_config["configurable"]["checkpoint_id"] if generic_delta else None)
            if not generic_delta:
                # 真实图的调度通道已经消费，版本仍在也不能被误判为Delta依赖。
                assert connection.execute("SELECT 1 FROM checkpoint_channels WHERE value_state='absent' "
                                          "AND channel_version IS NOT NULL AND channel_name LIKE 'branch:%' LIMIT 1").fetchone()


@pytest.mark.parametrize("anchor_mode", ["inclusive", "before"])
async def test_product_graph_history_selector_is_read_only_and_preserves_execution_head(
    runtime_case: RuntimeCase, anchor_mode: str,
) -> None:
    case = runtime_case
    container = case.runner.container
    jobs = container.job_service
    assert isinstance(jobs, JobService)
    session = await container.session_service.create(SessionCreateRequest(title="真实图历史只读入口"))
    accepted = []
    first_messages = None
    for content in ("历史第一轮", "历史第二轮"):
        result = await container.session_orchestrator.submit_user_message(session.session_id, MessageRunRequest(
            message=MessageCreateRequest(content=content), run=RunOptions(), operation_id=new_message_operation_id(),
        ))
        accepted.append(result)
        task = jobs._jobs[result.job_id].task
        assert task is not None
        await asyncio.wait_for(asyncio.shield(task), 20)
        assert (await jobs.get(result.job_id)).status == JobStatus.completed
        graph = case.compiled[-1][1]
        assert isinstance(graph, CompiledStateGraph)
        config = cast(RunnableConfig, build_checkpoint_config(result.thread_id))
        owner = MutationIntentOwner(session.session_id, result.thread_id)
        with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
            state = await graph.aget_state(config)
        if first_messages is None:
            first_messages = [(message.id, message.type, message.content) for message in state.values["messages"]]
    assert accepted[0].thread_id == accepted[1].thread_id
    assert [message.content for message in state.values["messages"] if isinstance(message, HumanMessage)] == [
        "历史第一轮", "历史第二轮",
    ]
    saver = case.runner.saver
    storage = saver._storage.storage
    rollout = storage.root(session.session_id, thread_id=owner.thread_id)
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        history_config = saver.history_replay(config, turn_id=accepted[0].turn_id, anchor_mode=anchor_mode)
        assert "configurable" in history_config
        with storage._connect(owner.thread_id, session_id=session.session_id, read_only=True) as connection:
            frozen = tuple(connection.iterdump())
        frozen_jsonl = (rollout / "rollout.jsonl").read_bytes()
        cold = RolloutCheckpointSaver(storage.sessions_dir)
        expected = first_messages if anchor_mode == "inclusive" else []
        selected = cold.get_tuple(history_config)
        assert selected is not None
        snapshot = selected.checkpoint["channel_values"]["messages"]
        assert isinstance(snapshot, _DeltaSnapshot)
        assert [(message.id, message.type, message.content) for message in snapshot.value] == expected
        sync = graph.get_state(history_config)
        asynchronous = await graph.aget_state(history_config)
        for historical in (sync, asynchronous):
            assert [(message.id, message.type, message.content) for message in historical.values["messages"]] == expected
            assert "configurable" in historical.config
            assert historical.config["configurable"]["history_view_id"] == history_config["configurable"]["history_view_id"]
        replacement = {"messages": [HumanMessage(id="history-write-must-not-exist", content="禁止写入历史")]}
        with pytest.raises(ValueError, match="history-projection-read-only"):
            graph.update_state(history_config, replacement, as_node="model")
        with pytest.raises(ValueError, match="history-projection-read-only"):
            await graph.aupdate_state(history_config, replacement, as_node="model")
        with storage._connect(owner.thread_id, session_id=session.session_id, read_only=True) as connection:
            assert tuple(connection.iterdump()) == frozen
        assert (rollout / "rollout.jsonl").read_bytes() == frozen_jsonl
    assert len(case.model_requests) == 2
    successor = await container.session_orchestrator.submit_user_message(session.session_id, MessageRunRequest(
        message=MessageCreateRequest(content="历史查看后的第三轮"), run=RunOptions(), operation_id=new_message_operation_id(),
    ))
    task = jobs._jobs[successor.job_id].task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), 20)
    assert (await jobs.get(successor.job_id)).status == JobStatus.completed
    assert len(case.model_requests) == 3
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        continued = await graph.aget_state(config)
    assert [message.content for message in continued.values["messages"] if isinstance(message, HumanMessage)] == [
        "历史第一轮", "历史第二轮", "历史查看后的第三轮",
    ]
    assert successor.turn_id not in {item.turn_id for item in accepted}


async def test_fork_preserves_original_plugin_history_without_reselecting_it(fork_context, fork_provider_prepare):
    context = fork_context
    saver = context.saver
    source = await context.sessions.create(SessionCreateRequest(title="插件来源"))
    thread = saver._storage.storage.main_thread_id(source.session_id)
    registry = ResourceRegistry()
    current = published_plugin_catalog(context.workspace, registry, get_current_gateway_id(), "1")

    async def catalog():
        return current

    service = MessageService(main_thread_resolver=context.sessions.path_resolver.main_thread_id,
        checkpointer=saver, workspace_root=context.workspace, skill_catalog=catalog)
    [plugin] = await service.list_composer_plugins("Chat")
    message = await service.prepare_user_input(source.session_id, MessageCreateRequest(
        content="来源问题", skill_selection=MessageSkillSelection(plugin_refs=[plugin.id])))
    admission = accept_queued_message(service, message).cursor.admission
    _start_queued_turn(saver, source.session_id, thread, admission.job_id)
    _, user = saver.accepted_user_message(source.session_id, thread_id=thread, job_id=admission.job_id,
                                          message_id=message.message_id)
    with _execution_scope(admission):
        await saver.aput(build_checkpoint_config(thread), _checkpoint("plugin-source", [user]),
                         {"source": "input", "step": 1, "parents": {}}, {"messages": "1", "counter": "1"})
    fork_provider_prepare(context, source.session_id, admission.execution_id,
        ContextSourceManager(owner=ContextSourceOwnerKey(source.session_id, thread), control_state_port=saver),
        "source-plugin", attempt=1, outcome="completed_empty", registry=registry)
    saver.converge_execution(source.session_id, thread_id=thread, turn_id=admission.turn_id,
                             execution_id=admission.execution_id, outcome="completed_empty", turn_status="completed_empty")
    target = await context.forks.fork(await _fork_request(context, source.session_id, creation_kind="new_session_main"))
    current = published_plugin_catalog(context.workspace, registry, get_current_gateway_id(), "2")
    target_id = target.session.session_id
    followup = await service.prepare_user_input(target_id, MessageCreateRequest(content="分支问题"))
    assert "message_plugins" not in followup.metadata
    new = accept_queued_message(service, followup).cursor.admission
    _start_queued_turn(saver, target_id, target.thread_id, new.job_id)
    prepared = fork_provider_prepare(context, target_id, new.execution_id,
        ContextSourceManager(owner=ContextSourceOwnerKey(target_id, target.thread_id), control_state_port=saver),
        "fork-plugin", attempt=1, outcome="completed_empty", registry=registry)
    # 同一内容块的元数据与 search_tools 查询都含 ID，按用户输入核对唯一性。
    inputs = [item.content for item in prepared["messages"] if isinstance(item, HumanMessage)]
    assert inputs == [user.content, "分支问题"]
    assert isinstance(user.content, list)
    [mention] = [block for block in user.content if isinstance(block, dict)
                 and block.get("metadata", {}).get("kind") == "message_plugin"]
    assert mention["metadata"]["id"] == plugin.id
    assert mention["text"].count(plugin.id) == 1
    assert plugin.id not in current.plugins
    saver.converge_execution(target_id, thread_id=target.thread_id, turn_id=new.turn_id,
                             execution_id=new.execution_id, outcome="completed_empty", turn_status="completed_empty")
