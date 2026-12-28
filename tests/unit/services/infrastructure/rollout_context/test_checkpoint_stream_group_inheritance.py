"""未变化的消息通道继承时，保留封存的 stream 组及 checkpoint 组。"""

from copy import deepcopy

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    checkpoint_messages,
    message_snapshot,
)
from app.services.infrastructure.rollout_context.checkpoint.durable import (
    message_writes,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)
from app.services.infrastructure.rollout_context.runtime.stream_accumulator import (
    CanonicalBlockAccumulator,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items import store
from app.services.orchestration.execution_step.stream_bindings import CanonicalItemSink


@pytest.fixture
def stream_group_checkpoint(source_seal_case):
    case = source_seal_case
    saver, owner = case.saver, case.owner
    execution = str(case.accepted["initial_execution_id"])
    admission = saver.execution_admission(owner.session_id, thread_id=owner.thread_id, execution_id=execution)
    stream = CanonicalBlockAccumulator(
        turn_id=admission.turn_id, execution_id=execution,
        producer_id="parallel-model-call", model_call_id="parallel-model-call",
    )
    for index, call in enumerate(("first", "second")):
        stream.accept({
            "block_id": call, "block_index": index, "carrier_type": "tool_call",
            "tool_call_id": call, "name": "read", "args": {"path": f"{call}.txt"},
        })
    codec = LangChainMessageCodec()
    storage = saver._storage.storage
    with (
        session_thread_owner_scope(MutationIntentOwner(owner.session_id, owner.thread_id), langgraph_thread_id=owner.thread_id),
        execution_admission_scope(admission, langgraph_thread_id=owner.thread_id),
    ):
        root, = storage.read_items(owner.session_id, owner.thread_id)
        items = stream.finalize(first_item_sequence=2)
        saver.append_items(owner.session_id, items, thread_id=owner.thread_id)
        assert items[0].message_group_id == items[1].message_group_id
        assert [(item.projection_group.ordinal, item.projection_group.size) for item in items] == [(0, 2), (1, 2)]
        checkpoint = empty_checkpoint()
        checkpoint["id"] = "parallel-parent"
        checkpoint["channel_values"] = {"messages": [
            codec.from_dict(codec.project_message((root,))),
            codec.from_dict(codec.project_message(items)),
            AIMessage(
                id="explicit-group", content="保留有序正文",
                tool_calls=[{"id": "third", "name": "read", "args": {"path": "third.txt"}}],
                response_metadata={"model_call_id": "group-model-call"},
            ),
        ]}
        checkpoint["channel_versions"] = {"messages": "1"}
        checkpoint["updated_channels"] = ["messages"]
        config = saver.put(build_checkpoint_config(owner.thread_id), checkpoint, {"source": "unit"}, {"messages": "1"})
        restored = saver.get_tuple(config)
        assert restored is not None
        expected = deepcopy(restored.checkpoint["channel_values"]["messages"])
        assert len(expected[-1].response_metadata["canonical_item_manifests"]) == 2
        yield saver, owner, config, expected


def test_observation_pages_do_not_consume_lookahead_or_require_a_final_empty_page(stream_group_checkpoint):
    saver, owner, *_ = stream_group_checkpoint
    read = saver._storage.compactions.observation_increment
    target = owner.session_id, owner.thread_id
    end, expected, more = read(*target, after_sequence=0)
    assert len(expected) >= 3 and not more
    cursor, items = 0, []
    for _ in range(end):
        cursor, page, more = read(*target, after_sequence=cursor, limit=1)
        items.extend(page)
        assert more == (cursor < end)
        if not more:
            break
    assert cursor == end and tuple(items) == expected
    assert read(*target, after_sequence=end) == (end, (), False)


def _successor():
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "parallel-successor"
    checkpoint["channel_values"] = {"counter": 1}
    checkpoint["channel_versions"] = {"messages": "1", "counter": "2"}
    checkpoint["updated_channels"] = ["counter"]
    return checkpoint


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["sync", "async"])
async def test_unchanged_messages_inherit_stream_items_and_explicit_group(stream_group_checkpoint, entrypoint):
    saver, owner, config, expected = stream_group_checkpoint
    jsonl = saver._storage.storage.jsonl_path(owner.session_id, thread_id=owner.thread_id)
    original_body = jsonl.read_bytes()
    if entrypoint == "async":
        saved = await saver.aput(config, _successor(), {"source": "unit"}, {"counter": "2"})
        restored = await saver.aget_tuple(saved)
    else:
        saved = saver.put(config, _successor(), {"source": "unit"}, {"counter": "2"})
        restored = saver.get_tuple(saved)
    assert restored.checkpoint["channel_values"]["messages"] == expected
    assert [call["id"] for call in expected[1].tool_calls] == ["first", "second"]
    assert len(expected[-1].response_metadata["canonical_item_manifests"]) == 2
    assert jsonl.read_bytes() == original_body
    with type(saver)(saver._storage.storage.sessions_dir) as reopened:
        assert reopened.get_tuple(saved).checkpoint["channel_values"]["messages"] == expected


async def test_graph_only_checkpoint_freezes_changed_source_even_when_binding_returns(
    stream_group_checkpoint, source_seal_case,
):
    saver, owner, config, _ = stream_group_checkpoint
    manager = source_seal_case.manager()
    fixed, changed = (
        ContextSourceDescriptor(f"skill:{name}", "skill", name, "说明", f"skills/{name}")
        for name in ("z", "a")
    )
    manager.register(fixed, changed, tracking_status="tracked", binding_revision="v1")
    async with saver.execution_connections(owner.session_id, owner.thread_id):
        assert await saver.aget_tuple(config) is not None
        for step, binding in enumerate((None, None, "v2", "v1"), start=2):
            if binding is not None:
                await saver.flush_writes()
                manager.register(changed, binding_revision=binding)
            checkpoint = _successor()
            checkpoint["id"] = f"graph-{step}"
            checkpoint["channel_versions"]["counter"] = str(step)
            config = await saver.aput(config, checkpoint, {"source": "loop"}, {"counter": str(step)})

    with saver._storage.storage.read_connection(owner.session_id, owner.thread_id) as connection:
        snapshots = connection.execute(
            "SELECT checkpoint_id,state_set_id FROM checkpoint_context_source_snapshots "
            "WHERE source_count=2 ORDER BY checkpoint_id"
        ).fetchall()
        sources = connection.execute(
            "SELECT source_id,binding_revision,state_revision FROM checkpoint_context_source_entries "
            "ORDER BY checkpoint_id,source_id"
        ).fetchall()
    assert [checkpoint for checkpoint, _ in snapshots] == ["graph-2", "graph-3", "graph-4", "graph-5"]
    assert snapshots[0][1] == snapshots[1][1]
    assert sources == [
        row for binding, revision in (("v1", 1), ("v1", 1), ("v2", 2), ("v1", 3))
        for row in (("skill:a", binding, revision), ("skill:z", "v1", 1))
    ]


def test_incomplete_explicit_group_still_rejects_checkpoint(stream_group_checkpoint):
    saver, owner, config, expected = stream_group_checkpoint
    storage = saver._storage.storage
    member = expected[-1].response_metadata["canonical_item_manifests"][0]["item_id"]
    with storage.write_connection(owner.session_id, owner.thread_id) as connection:
        # 只破坏组成员关联，让缺失成员进入继承校验，保留其它表引用的 Item。
        connection.execute("UPDATE item_catalog SET message_group_id=NULL WHERE item_id=?", (member,))
        connection.commit()
    jsonl = storage.jsonl_path(owner.session_id, thread_id=owner.thread_id)
    original_body = jsonl.read_bytes()
    with pytest.raises(RuntimeError, match="继承消息 selection 缺少完整 canonical group"):
        saver.put(config, _successor(), {"source": "unit"}, {"counter": "2"})
    with storage.read_connection(owner.session_id, owner.thread_id) as connection:
        assert connection.execute("SELECT checkpoint_id FROM checkpoints").fetchall() == [("parallel-parent",)]
    assert jsonl.read_bytes() == original_body


def test_appending_checkpoint_reuses_unchanged_history_blocks(stream_group_checkpoint, monkeypatch):
    saver, _, config, expected = stream_group_checkpoint
    messages = [*expected, *(
        AIMessage(id=f"tail-{i}", content=f"正文 {i}", response_metadata={"model_call_id": f"call-{i}"})
        for i in range(2 * store.BLOCK_SIZE)
    )]

    def append(parent, version):
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": list(messages)}
        checkpoint["updated_channels"] = ["messages"]
        checkpoint["channel_versions"] = {"messages": version}
        return saver.put(parent, checkpoint, {}, {"messages": version})

    parent = append(config, "2")
    original = saver.get_tuple(parent).checkpoint["channel_values"]["messages"]
    written = []
    store_block = store.store_block

    def record(*args, **kwargs):
        block = store_block(*args, **kwargs)
        written.append(block)
        return block

    monkeypatch.setattr(store, "store_block", record)
    messages.append(AIMessage(id="last", content="追加", response_metadata={"model_call_id": "last-call"}))
    child = append(parent, "3")
    # 历史和 messages 各写一个尾块，前缀含两种独立的消息组。
    assert len(written) == 2
    with type(saver)(saver._storage.storage.sessions_dir) as cold:
        assert cold.get_tuple(parent).checkpoint["channel_values"]["messages"] == original
        current = cold.get_tuple(child).checkpoint["channel_values"]["messages"]
        assert current[:-1] == original and current[-1].content == "追加"


async def test_inherited_snapshot_only_resolves_new_anchor_once(stream_group_checkpoint, monkeypatch):
    saver, owner, parent, expected = stream_group_checkpoint
    storage = saver._storage.storage
    statements = []
    create_view = storage._create_view

    def trace_view(connection, *args, **kwargs):
        connection.set_trace_callback(statements.append)
        try:
            return create_view(connection, *args, **kwargs)
        finally:
            connection.set_trace_callback(None)

    monkeypatch.setattr(storage, "_create_view", trace_view)
    async with saver.execution_connections(owner.session_id, owner.thread_id):
        assert (await saver.aget_tuple(parent)).config == parent
        child = empty_checkpoint()
        child["channel_values"] = {"messages": message_snapshot([*expected, AIMessage(id="tail", content="新增")])}
        child["channel_versions"] = {"messages": "2"}
        child["updated_channels"] = ["messages"]
        saved = await saver.aput(parent, child, {}, {"messages": "2"})

    # 历史有两个显式组的全部成员。独立的 messages 选集各取一个末尾 anchor。
    with storage.read_connection(owner.session_id, owner.thread_id) as connection:
        history, messages = connection.execute(
            "SELECT c.view_id,channel.context_view_id FROM checkpoints c JOIN checkpoint_channels channel "
            "USING(checkpoint_id) WHERE checkpoint_id=? AND channel_name='messages'", (child["id"],),
        ).fetchone()
        items = store.read_members(connection, history)
        anchors = store.read_members(connection, messages)
        assert len(items) == 6
        assert [row[0] for row in anchors] == [items[i][0] for i in (0, 2, 4, 5)]
    with type(saver)(storage.sessions_dir) as cold:
        restored = checkpoint_messages(cold, cold.get_tuple(saved))
        assert restored[:-1] == expected and restored[-1].content == "新增"
    lookups = [sql for sql in statements if "WHERE m.message_sequence IN (" in sql]
    assert len(lookups) == 1 and "WHERE m.message_sequence IN (4)" in lookups[0]


@pytest.mark.parametrize(("history_size", "stream_first"), [(1, False), (16, False), (272, False), (123, True)])
async def test_verified_append_reuses_both_frozen_views(
    stream_group_checkpoint, source_seal_case, monkeypatch, history_size, stream_first,
):
    saver, owner, parent, expected = stream_group_checkpoint
    storage = saver._storage.storage
    history = [*expected, *(AIMessage(id=f"old-{i}", content=f"旧正文 {i}") for i in range(history_size))]
    call = AIMessage(
        id="call", content="新组", tool_calls=[{"name": "read", "id": "fresh", "args": {}}],
        response_metadata={"model_call_id": "fresh-call"},
    )
    result = ToolMessage(id="result", tool_call_id="fresh", content="新结果")
    async with saver.execution_connections(owner.session_id, owner.thread_id):
        assert await saver.aget_tuple(parent)
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": message_snapshot(history)}
        checkpoint["channel_versions"] = {"messages": "2"}
        checkpoint["updated_channels"] = ["messages"]
        base = await saver.aput(parent, checkpoint, {}, {"messages": "2"})
        await saver.flush_writes()

        # 记录 SQLite 虚拟机步数，避免聚合成一行掩盖整表扫描。
        steps = []
        append = saver._writer.append_checkpoint

        def measure(**kwargs):
            connection = kwargs["writer_connection"]
            ticks = 0

            def tick():
                nonlocal ticks
                ticks += 1

            connection.set_progress_handler(tick, 100)
            try:
                append(**kwargs)
            finally:
                connection.set_progress_handler(None, 0)
                steps.append(ticks * 100)

        with monkeypatch.context() as patch:
            patch.setattr(saver._writer, "append_checkpoint", measure)
            rereads = []
            read_group = message_writes.read_message_group

            def count_pending_reads(*args, **kwargs):
                rereads.append(kwargs["offset"])
                return read_group(*args, **kwargs)

            patch.setattr(message_writes, "read_message_group", count_pending_reads)
            patch.setattr(storage, "_view_message_sequences_from_connection",
                          lambda *_: pytest.fail("纯追加不应展开父消息序列"))
            if stream_first:
                # 前 5 个历史成员和 123 个旧输出正好填满一页。stream 先落盘，图经纯状态节点后采用该组。
                with storage.read_connection(owner.session_id, owner.thread_id) as connection:
                    saver.active_writes().selection.item_sequence = connection.execute(
                        "SELECT last_item_sequence FROM database_meta WHERE singleton_id=1"
                    ).fetchone()[0]
                sink = CanonicalItemSink(saver, session_id=owner.session_id, thread_id=owner.thread_id, checkpoint_ns="")
                await sink.append(LangChainMessageCodec().items_for_message(
                    call, item_sequence=1, message_id=call.id, turn_id=source_seal_case.accepted["turn_id"],
                    execution_id=source_seal_case.accepted["initial_execution_id"],
                    timestamp=utc_now_text(), model_call_id="fresh-call",
                ))
            else:
                patch.setattr(storage, "_create_view", lambda *_args, **_kwargs: pytest.fail("纯追加不应重建完整视图"))
            graph = _successor()
            graph["channel_versions"]["messages"] = "2"
            saved = await saver.aput(base, graph, {}, {"counter": "2"})
            for version, message in (("3", call), ("4", result)):
                await saver.aput_writes(saved, [("messages", [message])], f"task-{version}", "step")
                updated = empty_checkpoint()
                updated["channel_versions"] = {"messages": version}
                updated["updated_channels"] = ["messages"]
                saved = await saver.aput(saved, updated, {}, {"messages": version})
            await saver.flush_writes()
            assert not rereads, "发布 pending 引用不应重读同一事务已核验的消息组"
        print(f"checkpoint-append history={history_size} sqlite_steps={steps}")
    with storage.read_connection(owner.session_id, owner.thread_id) as connection:
        views = connection.execute(
            "SELECT c.view_id,channel.context_view_id,r.submitted_message_ranges_json "
            "FROM checkpoints c JOIN checkpoint_channels channel USING(checkpoint_id) "
            "JOIN checkpoint_runtime r USING(checkpoint_id) WHERE channel.channel_name='messages' "
            "ORDER BY c.control_sequence",
        ).fetchall()
        if stream_first:
            assert views[1][1:] == views[2][1:]
            assert views[2][0] == views[3][0] != views[1][0]
        else:
            assert views[1] == views[2]
        for column, added in ((0, 3), (1, 2)):
            before, after = (store.read_members(connection, views[i][column]) for i in (1, -1))
            assert after[:len(before)] == before
            assert len(after) == len(before) + added
        assert views[-1][2] == f"[[1,{len(history) + 2}]]"
    with type(saver)(storage.sessions_dir) as cold:
        restored = checkpoint_messages(cold, cold.get_tuple(saved))
        assert [message.id for message in restored] == [message.id for message in (*history, call, result)]
        assert restored[-1].content == result.content
        anchor, before = cold.materialize_turn_anchor(
            saved, turn_id=source_seal_case.accepted["turn_id"], anchor_mode="before",
        )
        assert before == [] and anchor.state_header_checkpoint_id == "parallel-parent"


@pytest.mark.parametrize("selected", [True, False])
async def test_verified_graph_append_keeps_independent_stream_selection(
    stream_group_checkpoint, source_seal_case, selected, monkeypatch,
):
    saver, owner, parent, expected = stream_group_checkpoint
    storage = saver._storage.storage
    execution = source_seal_case.accepted["initial_execution_id"]
    stream = CanonicalBlockAccumulator(
        turn_id=source_seal_case.accepted["turn_id"], execution_id=execution,
        producer_id="independent", model_call_id="independent",
    )
    stream.accept({
        "block_id": "standalone", "block_index": 0, "carrier_type": "tool_call",
        "tool_call_id": "standalone", "name": "read", "args": {},
    })
    item, = stream.finalize(first_item_sequence=1)
    async with saver.execution_connections(owner.session_id, owner.thread_id):
        assert await saver.aget_tuple(parent)
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": message_snapshot(expected)}
        checkpoint["channel_versions"] = {"messages": "2"}
        checkpoint["updated_channels"] = ["messages"]
        base = await saver.aput(parent, checkpoint, {}, {"messages": "2"})
        await saver.flush_writes()
        # 同一父 checkpoint 之外已有独立展示事实。派发资格继续沿已发布的选集。
        saver.append_items(owner.session_id, [item], thread_id=owner.thread_id, context_selected=selected)
        await saver.aput_writes(base, [("messages", [AIMessage(id="fresh", content="新增")])], "task", "step")
        updated = empty_checkpoint()
        updated["channel_versions"] = {"messages": "3"}
        updated["updated_channels"] = ["messages"]
        saved = await saver.aput(base, updated, {}, {"messages": "3"})
        await saver.flush_writes()
        # 图已越过独立 stream 消息。后续纯图节点和两种新增消息均不能填补旧缺口。
        call = AIMessage(
            id="next-call", content="", tool_calls=[{"name": "read", "id": "next", "args": {}}],
            response_metadata={"model_call_id": "next-model"},
        )
        result = ToolMessage(id="next-result", tool_call_id="next", content="图结果")

        def append_stream(message, model_call_id):
            saver.append_items(owner.session_id, LangChainMessageCodec().items_for_message(
                message, item_sequence=1, message_id=message.id,
                turn_id=source_seal_case.accepted["turn_id"], execution_id=execution,
                timestamp=utc_now_text(), model_call_id=model_call_id,
            ), thread_id=owner.thread_id)

        with monkeypatch.context() as patch:
            patch.setattr(storage, "_view_message_sequences_from_connection",
                          lambda *_: pytest.fail("旧缺口不变时不应展开父消息序列"))
            # 独立回执先到，图仅采用随后同序的调用组。下一条结果则有各自的 ID。
            append_stream(ToolMessage(id="prior-result", tool_call_id="standalone", content="独立回执"), "independent")
            graph = _successor()
            graph["channel_versions"]["messages"] = "3"
            saved = await saver.aput(saved, graph, {}, {"counter": "2"})
            for version, message in (("4", call), ("5", result)):
                await saver.flush_writes()
                append_stream(call if message is call else result.model_copy(update={"id": "independent-result"}), "next-model")
                await saver.aput_writes(saved, [("messages", [message])], f"task-{version}", "step")
                updated = empty_checkpoint()
                updated["channel_versions"] = {"messages": version}
                updated["updated_channels"] = ["messages"]
                saved = await saver.aput(saved, updated, {}, {"messages": version})
            await saver.flush_writes()
    with storage.read_connection(owner.session_id, owner.thread_id) as connection:
        history, messages = connection.execute(
            "SELECT c.view_id,channel.context_view_id FROM checkpoints c JOIN checkpoint_channels channel "
            "USING(checkpoint_id) WHERE checkpoint_id=? AND channel_name='messages'", (updated["id"],),
        ).fetchone()
        assert connection.execute(
            "SELECT view_id,visible,context_selected FROM context_view_items WHERE view_id IN (?,?) AND item_id=?",
            (history, messages, item.item_id),
        ).fetchall() == [(history, 1, int(selected))]
        # 图没有采用这条 stream 消息。其消息视图不能把这个不完整的 Turn 标为完整。
        assert connection.execute(
            "SELECT view_id FROM context_view_turns WHERE view_id IN (?,?) AND turn_id=?",
            (history, messages, source_seal_case.accepted["turn_id"]),
        ).fetchall() == [(history,)]
        assert storage._view_message_sequences_from_connection(connection, history) == list(range(1, 10))
        assert storage._view_message_sequences_from_connection(connection, messages) == [1, 2, 3, 5, 7, 9]
        assert connection.execute(
            "SELECT submitted_message_ranges_json FROM checkpoint_runtime WHERE checkpoint_id=?", (updated["id"],),
        ).fetchone() == ("[[1,3],[5,5],[7,7],[9,9]]",)
    with type(saver)(storage.sessions_dir) as cold:
        restored = checkpoint_messages(cold, cold.get_tuple(saved))
        assert [message.id for message in restored] == [
            *(message.id for message in expected), "fresh", call.id, result.id,
        ]


async def test_adopting_omitted_anchor_rechecks_turn_and_preserves_parent(stream_group_checkpoint):
    saver, owner, parent, expected = stream_group_checkpoint
    storage = saver._storage.storage
    async with saver.execution_connections(owner.session_id, owner.thread_id):
        assert await saver.aget_tuple(parent)
        partial = empty_checkpoint()
        partial["channel_values"] = {"messages": message_snapshot([expected[0], expected[2]])}
        partial["channel_versions"] = {"messages": "2"}
        partial["updated_channels"] = ["messages"]
        base = await saver.aput(parent, partial, {}, {"messages": "2"})
        # 图追加了早于当前尾部的真实 anchor，旧缺口已经补齐，不能直接继承父 Turn 坐标。
        await saver.aput_writes(base, [("messages", [expected[1]])], "recover", "step")
        complete = empty_checkpoint()
        complete["channel_versions"] = {"messages": "3"}
        complete["updated_channels"] = ["messages"]
        saved = await saver.aput(base, complete, {}, {"messages": "3"})
    with storage.read_connection(owner.session_id, owner.thread_id) as connection:
        assert connection.execute(
            "SELECT v.logical_turn_count,r.submitted_message_ranges_json FROM checkpoint_channels channel "
            "JOIN context_views v ON v.view_id=channel.context_view_id JOIN checkpoint_runtime r USING(checkpoint_id) "
            "WHERE channel.channel_name='messages' AND checkpoint_id IN (?,?) ORDER BY v.creation_sequence",
            (partial["id"], complete["id"]),
        ).fetchall() == [(0, "[[1,1],[3,3]]"), (1, "[[1,1],[3,3],[2,2]]")]
    with type(saver)(storage.sessions_dir) as cold:
        assert checkpoint_messages(cold, cold.get_tuple(base)) == [expected[0], expected[2]]
        # 补齐 Turn 后仍按图追加顺序读取，不能按 JSONL 物理序号重排。
        assert checkpoint_messages(cold, cold.get_tuple(saved)) == [expected[0], expected[2], expected[1]]
