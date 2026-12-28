"""官方 messages Delta 的真实图执行、同步异步和冻结历史恢复。"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Annotated, TypedDict

import pytest
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    RemoveMessage,
    ToolMessage,
)
from langgraph.channels import DeltaChannel
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Overwrite

from app.core.checkpoint_config import build_checkpoint_config
from app.domain.itemized.compaction import ApplyCompactionCandidateIntent
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessagesDeltaChannel,
    acheckpoint_messages,
    checkpoint_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.event_stream.reader import iter_agent_events
from tests.integration.backend.sessions.rollout_context.test_langgraph_channel_contract import (
    channel_owner,
)
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    _checkpoint,
    _execution_scope,
)
from tests.support.rollout.compaction_application import (
    generate_compaction_candidate,
)

__all__ = ["channel_owner"]


class MessageState(TypedDict):
    messages: Annotated[list[AnyMessage], MessagesDeltaChannel(snapshot_frequency=2)]


def _graph(saver, mutation):
    graph = StateGraph(MessageState)
    graph.add_node("first", lambda _: {"messages": [AIMessage(id="first", content="第一步")]})
    graph.add_node("second", lambda _: {"messages": mutation})
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", END)
    return graph.compile(checkpointer=saver)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_delta_put_validates_each_parent_body_once_per_commit(channel_owner, monkeypatch, asynchronous):
    saver, admission, user, sessions = channel_owner
    decoded = []
    parse = CanonicalItemRecord.from_dict

    def observe(envelope):
        decoded.append(envelope["item_id"])
        return parse(envelope)

    with _execution_scope(admission):
        config = build_checkpoint_config(admission.thread_id)
        root = _checkpoint("root", [])
        root["channel_values"] = {"messages": _DeltaSnapshot([user])}
        config = saver.put(config, root, {}, {"messages": "root"})
        for key in ("first", "second"):
            answer = AIMessage(id=key, content=f"原结果 {key}")
            checkpoint = _checkpoint(key, [])
            checkpoint["channel_values"] = {}
            decoded.clear()
            with monkeypatch.context() as patch:
                patch.setattr(CanonicalItemRecord, "from_dict", staticmethod(observe))
                if asynchronous:
                    await saver.aput_writes(config, [("messages", [answer])], key, "model")
                    config = await saver.aput(config, checkpoint, {}, {"messages": key})
                else:
                    saver.put_writes(config, [("messages", [answer])], key, "model")
                    config = saver.put(config, checkpoint, {}, {"messages": key})
            assert decoded.count(f"item-{user.id}") == 1
            assert len(decoded) == len(set(decoded))
        with RolloutCheckpointSaver(sessions) as cold:
            restored = checkpoint_messages(cold, cold.get_tuple(config))
            assert [item.content for item in restored] == [user.content, "原结果 first", "原结果 second"]


def test_delta_counter_update_inherits_frozen_views(channel_owner, monkeypatch):
    saver, admission, user, sessions = channel_owner
    with _execution_scope(admission):
        config = build_checkpoint_config(admission.thread_id)
        root = _checkpoint("root", [])
        root["channel_values"] = {"messages": _DeltaSnapshot([user])}
        parent = saver.put(config, root, {}, {"messages": "root"})
        child = _checkpoint("next", [], counter=1)
        del child["channel_values"]["messages"]
        child["channel_versions"]["messages"] = "root"
        child["updated_channels"] = ["counter"]
        storage = saver._storage.storage
        created = []
        create = storage._create_view

        def record_view(*args, **kwargs):
            created.append(kwargs.get("view_kind"))
            return create(*args, **kwargs)

        monkeypatch.setattr(storage, "_create_view", record_view)
        saved = saver.put(parent, child, {}, {"counter": "next"})
        assert created == []
        with RolloutCheckpointSaver(sessions) as cold:
            restored = cold.get_tuple(saved)
            assert restored.checkpoint["channel_values"]["counter"] == 1
            assert [item.id for item in checkpoint_messages(cold, restored)] == [user.id]


def test_delta_put_rechecks_parent_bytes_after_replay(channel_owner, monkeypatch):
    saver, admission, user, _sessions = channel_owner
    with _execution_scope(admission):
        config = build_checkpoint_config(admission.thread_id)
        root = _checkpoint("root", [])
        root["channel_values"] = {"messages": _DeltaSnapshot([user])}
        parent = saver.put(config, root, {}, {"messages": "root"})
        saver.put_writes(parent, [("messages", [AIMessage(id="answer", content="答复")])], "answer", "model")
        path = saver._storage.storage.jsonl_path(admission.session_id, thread_id=admission.thread_id)
        original = path.read_bytes()
        corrupt = b"\xff" + original[1:]
        append = saver._writer.append_checkpoint

        def damage_parent(**kwargs):
            path.write_bytes(corrupt)
            return append(**kwargs)

        monkeypatch.setattr(saver._writer, "append_checkpoint", damage_parent)
        checkpoint = _checkpoint("answer", [])
        checkpoint["channel_values"] = {}
        with pytest.raises(RuntimeError, match="无法解码"):
            saver.put(parent, checkpoint, {}, {"messages": "answer"})
        assert path.read_bytes() == corrupt
        path.write_bytes(original)
        assert saver.get_tuple(config).checkpoint["id"] == "root"


async def test_product_event_stream_commits_scheduler_before_tool_effect(channel_owner, monkeypatch):
    saver, admission, user, sessions = channel_owner
    committing = asyncio.Event()
    release = asyncio.Event()
    entered = asyncio.Event()
    observations = []
    original_put = saver.aput

    async def blocked_put(config, checkpoint, metadata, new_versions):
        if "branch:to:tools" in checkpoint["channel_values"]:
            committing.set()
            await release.wait()
        return await original_put(config, checkpoint, metadata, new_versions)

    monkeypatch.setattr(saver, "aput", blocked_put)

    def build_graph(checkpointer):
        graph = StateGraph(MessageState)
        graph.add_node("model", lambda _: {"messages": [AIMessage(id="carrier", content="冻结工具调度")]})

        async def tools(_state):
            entered.set()
            cold = RolloutCheckpointSaver(sessions)
            latest = await cold.aget_tuple(build_checkpoint_config(admission.thread_id))
            frozen = await build_graph(cold).aget_state(latest.config)
            observations.append((frozen.next, [message.id for message in frozen.values["messages"]]))
            return {}

        graph.add_node("tools", tools)
        graph.add_edge(START, "model")
        graph.add_edge("model", "tools")
        graph.add_edge("tools", END)
        return graph.compile(checkpointer=checkpointer)

    async def consume():
        async for _event in iter_agent_events(
            agent=build_graph(saver), input_payload={"messages": [user]},
            stream_config=build_checkpoint_config(admission.thread_id),
            session_id=admission.session_id, job_id=admission.job_id,
            message_stream_runtime=None, cancellation_signal=None,
            idle_model_timeout_seconds=None, initial_event_timeout_seconds=10,
            effective_tool_dispatch_timeout_seconds=10,
        ):
            pass

    with _execution_scope(admission):
        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(committing.wait(), timeout=5)
            # 异步持久化会在提交阻塞时进入 tools；同步模式必须等数据库提交完成。
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(entered.wait(), timeout=0.1)
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=10)
    assert entered.is_set()
    assert observations == [(("tools",), [user.id, "carrier"])]
    with saver._storage.storage.read_connection(admission.session_id, admission.thread_id) as connection:
        assert connection.execute(
            "SELECT current.context_view_id=parent.context_view_id,head.view_id=previous.view_id,"
            "head.control_sequence>previous.control_sequence "
            "FROM branches branch JOIN checkpoints head ON head.checkpoint_id=branch.head_checkpoint_id "
            "JOIN checkpoints previous ON previous.checkpoint_id=head.parent_checkpoint_id "
            "JOIN checkpoint_channels current ON current.checkpoint_id=head.checkpoint_id AND current.channel_name='messages' "
            "JOIN checkpoint_channels parent ON parent.checkpoint_id=head.parent_checkpoint_id AND parent.channel_name='messages' "
            "WHERE branch.status='active'",
        ).fetchone() == (1, 1, 1)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("mutation", ["append", "remove", "clear", "overwrite"])
async def test_message_delta_cold_graph_and_business_reader_match(channel_owner, asynchronous, mutation):
    saver, admission, user, sessions = channel_owner
    values = {
        "append": [AIMessage(id="second", content="第二步")],
        "remove": [RemoveMessage(id="first")],
        "clear": [RemoveMessage(id=REMOVE_ALL_MESSAGES), AIMessage(id="second", content="清空后新增")],
        "overwrite": Overwrite([AIMessage(id="second", content="仅保留第二步")]),
    }
    graph = _graph(saver, values[mutation])
    config = build_checkpoint_config(admission.thread_id)
    with _execution_scope(admission):
        actual = await graph.ainvoke({"messages": [user]}, config) if asynchronous else graph.invoke({"messages": [user]}, config)
        frozen = saver.get_tuple(config)
        fixed = saver.get_tuple(frozen.config)
        assert isinstance(fixed.checkpoint["channel_values"]["messages"], _DeltaSnapshot)
        cold_saver = RolloutCheckpointSaver(sessions)
        cold_graph = _graph(cold_saver, values[mutation])
        restored = await cold_graph.aget_state(frozen.config) if asynchronous else cold_graph.get_state(frozen.config)
        expected = [(message.id, message.content) for message in actual["messages"]]
        assert [(message.id, message.content) for message in restored.values["messages"]] == expected
        assert [(message.id, message.content) for message in checkpoint_messages(cold_saver, fixed)] == expected
        assert [(message.id, message.content) for message in await acheckpoint_messages(cold_saver, fixed)] == expected
        checkpoints = list(saver.list(config))
        assert any(isinstance(item.checkpoint["channel_values"].get("messages"), _DeltaSnapshot) for item in checkpoints)
        assert any(item.metadata.get("counters_since_delta_snapshot", {}).get("messages") for item in checkpoints)
        # 目标 pending 不提前参与已提交状态；按 ID 读取仍保持相同结果。
        saver.put_writes(frozen.config, [("messages", [AIMessage(id="pending", content="尚未执行")])], "unapplied", "unapplied-path")
        assert [(message.id, message.content) for message in checkpoint_messages(cold_saver, fixed)] == expected

@pytest.mark.parametrize("mutation", [
    {"role": "assistant", "content": "原生字典输入"},
    ("assistant", "原生元组输入"),
    AIMessageChunk(content="流式分片输入"),
])
async def test_raw_message_like_gets_stable_id_before_write_and_cold_replay(channel_owner, mutation):
    saver, admission, user, sessions = channel_owner
    graph = _graph(saver, mutation)
    config = build_checkpoint_config(admission.thread_id)
    with _execution_scope(admission):
        result = await graph.ainvoke({"messages": [user]}, config)
        expected = [(message.id, message.type, message.content) for message in result["messages"]]
        assert all(message_id for message_id, _, _ in expected)
        assert all(not isinstance(message, AIMessageChunk) for message in result["messages"])
        cold = RolloutCheckpointSaver(sessions)
        fixed = saver.get_tuple(config).config
        for _ in range(2):
            restored = await cold.aget_tuple(fixed)
            assert [(message.id, message.type, message.content) for message in await acheckpoint_messages(cold, restored)] == expected


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_conditional_edge_reads_tool_message_before_pending_write(channel_owner, asynchronous):
    saver, admission, user, sessions = channel_owner
    output = ToolMessage(content="条件边前的工具结果", tool_call_id="fresh-read-call")
    observed = []
    graph = StateGraph(MessageState)
    graph.add_node("tool", lambda _: {"messages": [output]})

    def route(state):
        observed.append(state["messages"][-1].id)
        return END

    graph.add_edge(START, "tool")
    graph.add_conditional_edges("tool", route)
    compiled = graph.compile(checkpointer=saver)
    config = build_checkpoint_config(admission.thread_id)
    with _execution_scope(admission):
        actual = await compiled.ainvoke({"messages": [user]}, config) if asynchronous else compiled.invoke({"messages": [user]}, config)
        frozen = saver.get_tuple(config)
        cold = RolloutCheckpointSaver(sessions)
        restored = await acheckpoint_messages(cold, await cold.aget_tuple(frozen.config))
    assert observed == [output.id]
    assert output.id
    assert [message.id for message in restored] == [message.id for message in actual["messages"]]


@pytest.mark.parametrize("mutation", [
    {"role": "assistant", "content": "条件边字典"},
    ("assistant", "条件边元组"),
])
async def test_fresh_message_like_does_not_invent_unpersisted_identity(channel_owner, mutation):
    saver, admission, user, sessions = channel_owner
    graph = StateGraph(MessageState)
    graph.add_node("emit", lambda _: {"messages": mutation})
    observed = []

    def route(state):
        observed.append(state["messages"][-1].id)
        return END

    graph.add_edge(START, "emit")
    graph.add_conditional_edges("emit", route)
    config = build_checkpoint_config(admission.thread_id)
    with _execution_scope(admission):
        result = await graph.compile(checkpointer=saver).ainvoke({"messages": [user]}, config)
        fixed = saver.get_tuple(config).config
        cold = RolloutCheckpointSaver(sessions)
        restored = await acheckpoint_messages(cold, await cold.aget_tuple(fixed))
    assert observed == [None]
    assert result["messages"][-1].id
    assert [message.id for message in restored] == [message.id for message in result["messages"]]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("raw", [
    {"role": "assistant", "content": "删除同批字典"},
    ("assistant", "删除同批元组"),
])
async def test_fresh_raw_message_with_remove_has_no_temporary_identity(channel_owner, asynchronous, raw):
    saver, admission, user, sessions = channel_owner
    graph = StateGraph(MessageState)
    graph.add_node("emit", lambda _: {"messages": [raw, RemoveMessage(id=user.id)]})
    observed = []

    def route(state):
        observed.append([(message.id, message.content) for message in state["messages"]])
        return END

    graph.add_edge(START, "emit")
    graph.add_conditional_edges("emit", route)
    config = build_checkpoint_config(admission.thread_id)
    compiled = graph.compile(checkpointer=saver)
    with _execution_scope(admission):
        result = await compiled.ainvoke({"messages": [user]}, config) if asynchronous else compiled.invoke({"messages": [user]}, config)
        expected = [(message.id, message.content) for message in result["messages"]]
        cold = RolloutCheckpointSaver(sessions)
        restored = await acheckpoint_messages(cold, await cold.aget_tuple(saver.get_tuple(config).config))
    assert len(expected) == 1 and expected[0][0]
    assert observed == [[(None, expected[0][1])]]
    assert [(message.id, message.content) for message in restored] == expected


async def test_unknown_remove_fails_at_graph_entry(channel_owner):
    saver, admission, user, _sessions = channel_owner
    with _execution_scope(admission), pytest.raises(ValueError, match="doesn't exist"):
        await _graph(saver, [RemoveMessage(id="unknown")]).ainvoke(
            {"messages": [user]}, build_checkpoint_config(admission.thread_id),
        )


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_compaction_candidate_message_baseline_keeps_other_channel_replay_counters(
    channel_owner, compaction_summary_model, asynchronous,
):
    saver, admission, user, sessions = channel_owner

    class State(TypedDict):
        messages: Annotated[list[AnyMessage], MessagesDeltaChannel()]
        events: Annotated[list[str], DeltaChannel(lambda state, writes: [*state, *(entry for batch in writes for entry in batch)])]

    graph = StateGraph(State)
    graph.add_node("emit", lambda _: {"events": ["事件"], "messages": [AIMessage(id="answer", content="正文")]})
    graph.add_edge(START, "emit")
    graph.add_edge("emit", END)
    config = build_checkpoint_config(admission.thread_id)
    with _execution_scope(admission):
        compiled = graph.compile(checkpointer=saver)
        actual = (
            await compiled.ainvoke({"messages": [user], "events": ["输入"]}, config)
            if asynchronous else compiled.invoke({"messages": [user], "events": ["输入"]}, config)
        )
        before = saver.get_tuple(config)
        assert before is not None
        frozen, summary = await generate_compaction_candidate(
            saver,
            session_id=admission.session_id,
            thread_id=admission.thread_id,
            admission=admission,
            model=compaction_summary_model,
            candidate_id="delta-channel-compaction",
            task_id="delta-channel-compaction-task",
        )
        with saver._context_reader.open_snapshot(
            admission.session_id, admission.thread_id, frozen.checkpoint_ns,
        ) as snapshot:
            expected_view = saver._storage.checkpoints.active_view_id(snapshot)
        assert expected_view is not None
        intent = ApplyCompactionCandidateIntent(frozen, expected_view)
        adopted = saver.adopt_candidate(before.config, intent)
        # 运行状态前移后，多个 checkpoint 共用压缩后的历史。重复采用仍指向原采用点。
        next_step = _checkpoint("after-compaction", [], counter=1)
        next_step["channel_values"] = {"counter": 1}
        next_step["channel_versions"]["messages"] = adopted.checkpoint["channel_versions"]["messages"]
        next_step["updated_channels"] = ["counter"]
        saver.put(adopted.config, next_step, {}, {"counter": "after-compaction"})
        with saver._storage.storage.read_connection(admission.session_id, admission.thread_id) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE view_id=("
                "SELECT applied_view_id FROM context_compaction_candidates WHERE candidate_id=?)",
                (frozen.candidate_id,),
            ).fetchone() == (2,)
        replayed = saver.adopt_candidate(before.config, intent)
        assert replayed.config == adopted.config
        assert replayed.checkpoint["id"] == adopted.checkpoint["id"]
        after = saver.get_tuple(adopted.config)
        assert after is not None
        assert after.metadata["counters_since_delta_snapshot"]["events"] == before.metadata["counters_since_delta_snapshot"]["events"]
        assert "messages" not in after.metadata["counters_since_delta_snapshot"]
        assert after.checkpoint["channel_versions"]["messages"] != before.checkpoint["channel_versions"]["messages"]
        assert isinstance(saver.get_tuple(after.config).checkpoint["channel_values"]["messages"], _DeltaSnapshot)
        expected_messages = checkpoint_messages(saver, adopted)
        assert [message.id for message in expected_messages] == [f"summary-{frozen.candidate_id}"]
        assert expected_messages[0].response_metadata["compaction_summary"] is True
        assert summary.text in expected_messages[0].content
        assert user.id not in {message.id for message in expected_messages}
        assert "answer" not in {message.id for message in expected_messages}
        cold_graph = graph.compile(checkpointer=RolloutCheckpointSaver(sessions))
        restored = (
            await cold_graph.aget_state(after.config)
            if asynchronous else cold_graph.get_state(after.config)
        )
        assert restored.values["events"] == actual["events"]
        assert [(message.id, message.content) for message in restored.values["messages"]] == [
            (message.id, message.content) for message in expected_messages
        ]


def test_frozen_messages_use_local_selection_and_require_its_owner(channel_owner):
    saver, admission, user, sessions = channel_owner
    config = build_checkpoint_config(admission.thread_id)
    with _execution_scope(admission):
        _graph(saver, [AIMessage(id="second", content="第二步")]).invoke({"messages": [user]}, config)
        frozen = saver.get_tuple(config).config
        checkpoint_id = frozen["configurable"]["checkpoint_id"]
        index = saver._storage.storage.root(admission.session_id, thread_id=admission.thread_id) / "index.sqlite"
        owner = saver._storage.checkpoints
        assert owner.retire_settled_checkpoint_runtime(admission.session_id, admission.thread_id) == 0
        saver.converge_execution(
            admission.session_id, thread_id=admission.thread_id, turn_id=admission.turn_id,
            execution_id=admission.execution_id, outcome="cancelled", turn_status="cancelled",
        )
        assert owner.retire_settled_checkpoint_runtime(admission.session_id, admission.thread_id) > 0
        assert owner.retire_settled_checkpoint_runtime(admission.session_id, admission.thread_id) == 0
        cold = RolloutCheckpointSaver(sessions)
        history = cold.get_delta_channel_history(config=frozen, channels=["messages"])
        assert history["messages"]["writes"] == []
        assert [message.id for message in history["messages"]["seed"].value] == [user.id, "first", "second"]
        with sqlite3.connect(index) as connection:
            connection.execute(
                "UPDATE checkpoint_channel_bindings SET view_sequence=NULL "
                "WHERE checkpoint_sequence=(SELECT control_sequence FROM checkpoints WHERE checkpoint_id=?) "
                "AND channel_name='messages'",
                (checkpoint_id,),
            )
        for selector in (config, frozen):
            with pytest.raises(RuntimeError, match="checkpoint messages view 指针非法"):
                cold.get_tuple(selector)
        with pytest.raises(RuntimeError, match="checkpoint messages view 指针非法"):
            cold.get_delta_channel_history(config=frozen, channels=["messages"])
