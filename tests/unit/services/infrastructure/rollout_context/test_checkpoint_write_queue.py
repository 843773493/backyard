"""活动图的增量读取、慢盘反压与原连接租约内的有序结算。"""

import asyncio
import sqlite3
import sys
import tracemalloc
from threading import Event, get_ident
from time import perf_counter_ns
from typing import Annotated, TypedDict
from weakref import ref

import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph._internal._constants import NULL_TASK_ID
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.serde.types import SCHEDULED
from langgraph.graph import END, START, StateGraph

from app.agents.checkpoint_recovery import pending_tool_assistant
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_pause import (
    ExecutionPause,
    bind_execution_pause,
    execution_pause_boundary,
)
from app.core.session_thread_context import session_thread_owner_scope
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.plans.request import ContextRequestPlan
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessagesDeltaChannel,
    MessageWindow,
    checkpoint_messages,
    message_snapshot,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.pending_messages import (
    MESSAGE_REFERENCE_SERIALIZER,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    ExecutionWrites,
    current_execution_writes,
    flush_execution_writes,
    retained_bytes,
)


class _State(TypedDict):
    messages: Annotated[list[AnyMessage], MessagesDeltaChannel()]


@pytest.fixture
def graph(source_seal_case):
    saver = source_seal_case.saver
    session, thread = source_seal_case.owner.session_id, source_seal_case.owner.thread_id
    admission = saver.execution_admission(
        session, thread_id=thread, execution_id=str(source_seal_case.accepted["initial_execution_id"]),
    )
    codec = LangChainMessageCodec()
    root, = saver._storage.storage.read_items(session, thread)
    with (
        session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
        execution_admission_scope(admission, langgraph_thread_id=thread),
    ):
        yield saver, (session, thread), codec.from_dict(codec.project_message((root,)))


def _checkpoint(version, messages=None):
    value = empty_checkpoint()
    value["channel_versions"] = {"messages": version}
    value["updated_channels"] = ["messages"]
    if messages is not None:
        value["channel_values"] = {"messages": message_snapshot(messages)}
    return value


async def test_batch_inserts_only_references_for_committed_and_copublished_messages(graph, monkeypatch):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    parent = saver.put(config, _checkpoint("1", [root]), {"source": "input"}, {"messages": "1"})
    index = saver._storage.storage.index_path(owner[0], thread_id=owner[1])
    with sqlite3.connect(index) as connection:
        connection.execute(f"""
            CREATE TRIGGER reject_duplicate_message_body BEFORE INSERT ON pending_writes
            WHEN NEW.channel='messages' AND substr(NEW.serializer_name,1,{len(MESSAGE_REFERENCE_SERIALIZER)}) != '{MESSAGE_REFERENCE_SERIALIZER}'
            BEGIN SELECT RAISE(ABORT, '先写入了可直接引用的完整正文'); END
        """)
    monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
    answer = AIMessage(id="answer", content="同事务正文" * 2000, response_metadata={"model_call_id": "call"})
    async with saver.execution_connections(*owner):
        for _ in range(2):
            await saver.aput_writes(parent, [("messages", [answer])], "task", "step")
        child = await saver.aput(parent, _checkpoint("2"), {"source": "loop"}, {"messages": "2"})
        await flush_execution_writes()
    with type(saver)(saver._storage.storage.sessions_dir) as cold:
        assert cold.get_tuple(parent).pending_writes == [("task", "messages", [answer])]
        assert checkpoint_messages(cold, cold.get_tuple(child))[-1].content == answer.content
        cold.put_writes(parent, [("messages", [answer])], "task", "step")
        cold.put_writes(child, [("messages", [answer])], "later", "step")
        assert cold.get_tuple(child).pending_writes == [("later", "messages", [answer])]


async def test_active_delta_survives_slow_writer_and_cold_reopen(graph):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    release = Event()
    assistant = AIMessage(
        id="tool-parent", content="", tool_calls=[
            {"id": "read", "name": "read", "args": {}},
            {"id": "other", "name": "read", "args": {}},
        ],
        response_metadata={"model_call_id": "read-call"},
    )
    result = ToolMessage(id="result", tool_call_id="read", name="read", content="原文")
    earlier = ToolMessage(id="earlier", tool_call_id="other", name="read", content="先完成")
    async with saver.execution_connections(*owner):
        window = ref(saver.active_writes())
        selection = saver.active_writes().selection
        selection.item_sequence = 1
        await saver.active_writes().submit(lambda: release.wait(8), retained=())
        try:
            parent = await saver.aput(config, _checkpoint("1", [root]), {"source": "input"}, {"messages": "1"})
            await saver.aput_writes(parent, [("messages", [assistant])], "task-a", "step-a")
            second = await saver.aput(parent, _checkpoint("2"), {"source": "loop"}, {"messages": "2"})
            frozen = saver.active_writes().graph.head
            # 后声明的工具先结束。按实际 task_path 槽位排序，不能按调用或任务 ID 重新配对。
            await saver.aput_writes(second, [("messages", [earlier])], "task-z", "step-b")
            await saver.aput_writes(second, [("messages", [result])], "task-b", "step-c")
            earlier.id = "调用方改写"
            result.content = "调用方后来修改"
            final = await saver.aput(second, _checkpoint("3"), {"source": "loop"}, {"messages": "3"})
            assert [m.id for m in checkpoint_messages(saver, frozen)] == [root.id, "tool-parent"]
            with pytest.raises(RuntimeError, match="父链不连续"):
                await saver.aput(second, _checkpoint("4"), {}, {"messages": "4"})
            value = await saver.aget_tuple(config)
            assert value.config == final
            selected = selection.selected_items(owner[1])
            assert [item.item_sequence for item in selected] == [2, 3, 4, 5]
            assert [item.item_id for item in selected] == [
                "item-tool-parent-tool-call-0", "item-tool-parent", "item-earlier", "item-result",
            ]
            assert [m.tool_call_id for m in checkpoint_messages(saver, value)[-2:]] == ["other", "read"]
            assert checkpoint_messages(saver, value)[-1].content == "原文"
            assert saver.get_tuple(config) is None
        finally:
            release.set()
        await flush_execution_writes()
    # 即使调用方仍持有选集，已结清的写入窗口也不应等下一次循环 GC。
    await asyncio.sleep(0)
    assert window() is None
    with type(saver)(saver._storage.storage.sessions_dir) as cold:
        restored = cold.get_tuple(config)
        assert restored.config == final
        assert tuple(cold._storage.storage.read_items(*owner)[1:]) == selected
        assert [m.id for m in checkpoint_messages(cold, cold.get_tuple(second))] == [root.id, "tool-parent"]
        assert [m.content for m in checkpoint_messages(cold, restored)] == [root.content, "", "先完成", "原文"]
        assert [i.semantic_kind for i in cold._storage.storage.read_items(*owner)] == [
            "user_input", "tool_call", "tool_call", "tool_result", "tool_result",
        ]


@pytest.mark.parametrize(("count", "width"), [(10, 10000), (1000, 100), (10000, 10), (1000, 1000)])
async def test_graph_tail_only_accepts_new_rows_while_writer_lags(graph, monkeypatch, count, width):
    saver, owner, root = graph
    history = [root, *(AIMessage(id=f"old-{i}", content="x" * width) for i in range(count - 1))]
    config = build_checkpoint_config(owner[1])
    call = AIMessage(
        id="assistant", content="", tool_calls=[{"name": "read", "id": "tool", "args": {}}],
        response_metadata={"model_call_id": "model"},
    )
    result = ToolMessage(id="reply", tool_call_id="tool", content="结果")
    monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
    async with saver.execution_connections(*owner):
        queue = saver.active_writes()
        parent = await saver.aput(config, _checkpoint("1", history), {}, {"messages": "1"})
        queue.selection.item_sequence = count
        await queue.flush()
        charges = []
        with monkeypatch.context() as patch:
            patch.setattr(MessageWindow, "__iter__", lambda _: pytest.fail("接纳增量不能遍历父消息"))
            tracemalloc.start()
            try:
                start = perf_counter_ns()
                for version, message in (("2", call), ("3", result)):
                    await saver.aput_writes(parent, [("messages", [message])], f"task-{version}", "step")
                    saved = await saver.aput(parent, _checkpoint(version), {}, {"messages": version})
                    parent = saved
                    charges.append(queue._bytes)
                duration = perf_counter_ns() - start
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        print(f"graph-tail rows={count} width={width} acceptance_ns={duration} peak_bytes={peak}")
        assert len(queue.graph.head.checkpoint["channel_values"]["messages"].value) == count + 2
        if count >= 1000:
            # 两笔都尚未提交，第二笔只增加工具结果和图元数据，不应再增加一份历史 ID 索引。
            assert charges[1] - charges[0] < sys.getsizeof({message.id for message in history})
        await queue.flush()
        assert queue._bytes == 0
    with type(saver)(saver._storage.storage.sessions_dir) as cold:
        current = checkpoint_messages(cold, cold.get_tuple(saved))
        assert [message.id for message in current] == [message.id for message in (*history, call, result)]


async def test_graph_prefix_is_charged_until_last_queued_reader(graph, monkeypatch):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    history = AIMessage(id="large", content="x" * (192 * 1024))
    tail = AIMessage(id="tail", content="追加")
    start, release = Event(), Event()
    monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
    async with saver.execution_connections(*owner):
        queue = saver.active_writes()
        monkeypatch.setattr(queue, "_max_bytes", 300 * 1024)
        await queue.submit(lambda: start.wait(8), retained=())
        parent = await saver.aput(config, _checkpoint("1", [root, history]), {}, {"messages": "1"})
        first = queue.position
        await queue.submit(lambda: release.wait(8), retained=())
        try:
            await saver.aput_writes(parent, [("messages", [tail])], "task", "model")
            # 前后两笔引用同一份大正文，第二笔无需等待前一笔提交。
            second = await asyncio.wait_for(saver.aput(parent, _checkpoint("2"), {}, {"messages": "2"}), 1)
            start.set()
            await queue.flush(first)
            assert len(history.content) < queue._bytes < queue._max_bytes
            # 新正文替换原前缀时须重新计费。等待容量期间可取消，不得改变图头。
            replacement = AIMessage(id="other", content="y" * len(history.content))
            rewrite = asyncio.create_task(saver.aput(
                second, _checkpoint("3", [root, replacement]), {}, {"messages": "3"},
            ))
            await asyncio.sleep(0)
            assert not rewrite.done()
            rewrite.cancel()
            with pytest.raises(asyncio.CancelledError):
                await rewrite
            with pytest.raises(ValueError, match="超过容量"):
                await saver.aput(second, _checkpoint("3", [root, history, tail, replacement]), {}, {"messages": "3"})
            assert queue.graph.head.config == second
        finally:
            start.set()
            release.set()
    assert queue._bytes == 0
    assert [m.id for m in checkpoint_messages(saver, saver.get_tuple(second))] == [root.id, history.id, tail.id]


async def test_display_wait_is_passive_and_flush_starts_pending_batch(graph, monkeypatch):
    saver, owner, _ = graph
    monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
    queue = ExecutionWrites(saver, *owner)
    commits = []
    position = await queue.submit(lambda: commits.append(1), retained=())
    display = asyncio.create_task(queue.wait_committed(position))
    await asyncio.sleep(0)
    assert queue._timer is not None and not display.done()
    with pytest.raises(ValueError, match="未接纳"):
        await queue.wait_committed(position + 1)
    await asyncio.wait_for(queue.flush(position), timeout=2)
    await display
    assert queue._timer is None and commits == [1]
    await queue.close()


async def test_position_thread_handoff_and_cancellation(graph):
    saver, owner, _ = graph
    release = Event()
    seen = []
    loop_thread = get_ident()

    def first():
        assert current_execution_writes() is None
        seen.append("first")

    async with saver.execution_connections(*owner):
        try:
            position = await asyncio.to_thread(
                saver.active_writes().submit_sync, first, retained=(), on_committed=lambda: seen.append(get_ident()),
            )
            await saver.active_writes().submit(lambda: release.wait(8), retained=())
            await asyncio.wait_for(saver.flush_writes(position), timeout=2)
            assert seen == ["first", loop_thread]
            waiting = asyncio.create_task(saver.flush_writes())
            await asyncio.sleep(0)
            assert not waiting.done()
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        finally:
            release.set()


@pytest.mark.parametrize("max_count,max_bytes", [(1, 4096), (5, 1024)])
async def test_capacity_includes_inflight_and_write_error_is_sticky(graph, max_count, max_bytes):
    saver, owner, _ = graph
    queue = ExecutionWrites(saver, *owner, max_count=max_count, max_bytes=max_bytes)
    release = Event()
    failure = OSError("模拟写盘失败")
    body = {"image": bytes(600)}
    accepted = []

    def broken():
        assert release.wait(8)
        raise failure

    with pytest.raises(ValueError, match="超过容量"):
        await queue.submit(broken, retained={"image": bytes(max_bytes)})
    await queue.submit(broken, retained=body)
    try:
        waiting = asyncio.create_task(queue.submit(broken, retained=body, on_accepted=lambda: accepted.append(True)))
        await asyncio.sleep(0)
        assert not waiting.done()
    finally:
        release.set()
    for waiter in (waiting, queue.flush(), queue.close()):
        with pytest.raises(OSError) as caught:
            await waiter
        assert caught.value is failure
    assert not accepted
    with pytest.raises(OSError) as caught:
        queue.check()
    assert caught.value is failure
    with pytest.raises(OSError) as caught:
        await asyncio.to_thread(queue.submit_sync, broken, retained=body)
    assert caught.value is failure


@pytest.mark.parametrize("end", ["commit", "failure", "interrupt", "close", "pause", "pause_failure", "pause_interrupt", "pause_close"])
async def test_dispatch_wait_only_tracks_closed_physical_attempts(graph, end, monkeypatch):
    saver, owner, _ = graph
    monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
    queue = ExecutionWrites(saver, *owner)
    other = ExecutionWrites(saver, owner[0], "other-thread")
    scope = TurnExecutionScope("model-watermark")
    token = set_current_turn_execution_scope(scope)
    pause = ExecutionPause()
    release, held = Event(), Event()
    error = OSError("组 A 提交失败")

    def write():
        held.set()
        assert release.wait(10)
        if end.endswith("failure"):
            raise error

    async def dispatch():
        async with execution_pause_boundary():
            await queue.wait_provider_dispatch()
            queue.begin_provider_attempt()

    try:
        await dispatch()
        await queue.submit(write, retained=())
        queue.close_provider_group()
        queue.close_provider_group()  # 未发送的重复准备不占位。
        # 分组已闭合就没有可继续合并的写入。B 尚未准备时也应开始提交 A。
        assert await asyncio.to_thread(held.wait, 3)
        await dispatch()
        with bind_execution_pause(pause):
            waiting = asyncio.create_task(dispatch())  # SDK 再试，上一尝试没有新写入。
        await asyncio.sleep(0)
        assert not waiting.done()
        await other.wait_provider_dispatch()
        other.begin_provider_attempt()
        await other.close()
        if end.startswith("pause"):
            pause.request()
            await asyncio.wait_for(pause.wait_state_change("pausing"), 2)
            assert pause.state == "paused"
        if end.endswith("interrupt"):
            await scope.cancel("interrupt")
            with pytest.raises(ScopeCancelledError):
                await asyncio.wait_for(waiting, 2)
        elif end.endswith("close"):
            closing = asyncio.create_task(queue.close())
            with pytest.raises(RuntimeError, match="关闭"):
                await asyncio.wait_for(waiting, 2)
            release.set()
            await closing
        else:
            release.set()
            if end.endswith("failure"):
                with pytest.raises(OSError) as caught:
                    await asyncio.wait_for(waiting, 2)
                assert caught.value is error
                assert "最后确认位置=0，未确认范围=1..1" in error.__notes__[0]
            else:
                await queue.flush()
                if end == "pause":
                    assert not waiting.done()
                    pause.resume()
                await asyncio.wait_for(waiting, 2)
    finally:
        release.set()
        pause.resume()
        reset_current_turn_execution_scope(token)
        await scope.close()
        if end.endswith("failure"):
            with pytest.raises(OSError):
                await queue.close()
        else:
            await queue.close()


async def test_cold_pending_carrier_survives_scheduler_read_without_dispatch(graph):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    builder = StateGraph(_State)
    builder.add_node("model", lambda _: {})
    builder.add_node("tools", lambda _: pytest.fail("恢复预检不得触发工具"))
    builder.add_edge(START, "model")
    builder.add_edge("model", "tools")
    builder.add_edge("tools", END)
    assistant = AIMessage(
        id="carrier", content="", tool_calls=[{"id": "wait", "name": "wait_for_thread", "args": {}}],
        response_metadata={"model_call_id": "registered"},
    )
    agent = builder.compile(checkpointer=saver, interrupt_before=["tools"])
    await agent.ainvoke({"messages": [root]}, config)
    parent = saver.get_tuple(config).config
    # 真实 aget_state 会将该槽位作用于临时通道，但不会改写冻结基准。
    await saver.aput_writes(parent, [("messages", [assistant])], NULL_TASK_ID, "input")
    with type(saver)(saver._storage.storage.sessions_dir) as cold:
        snapshot = await builder.compile(checkpointer=cold, interrupt_before=["tools"]).aget_state(parent)
        assert snapshot.next == ("tools",)
        assert isinstance(snapshot.values["messages"], MessageWindow)
        assert pending_tool_assistant(snapshot.values["messages"]) == assistant
        assert [m.id for m in checkpoint_messages(cold, cold.get_tuple(parent))] == [root.id]


async def test_real_graph_runs_through_blocked_checkpoint_writer(graph):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    release = Event()
    builder = StateGraph(_State)
    builder.add_node("call", lambda _: {"messages": [AIMessage(
        id="assistant", content="", tool_calls=[{"id": "tool", "name": "read", "args": {}}],
        response_metadata={"model_call_id": "model-id"},
    )]})
    builder.add_node("read", lambda _: {"messages": [
        ToolMessage(id="result", name="read", content="返回", tool_call_id="tool"),
    ]})
    builder.add_edge(START, "call")
    builder.add_edge("call", "read")
    builder.add_edge("read", END)
    agent = builder.compile(checkpointer=saver)
    async with saver.execution_connections(*owner):
        saver.active_writes().selection.item_sequence = 1
        await saver.active_writes().submit(lambda: release.wait(10), retained=())
        try:
            output = await asyncio.wait_for(agent.ainvoke({"messages": [root]}, config), timeout=4)
            assert [m.id for m in output["messages"]] == [root.id, "assistant", "result"]
            assert [m.id for m in checkpoint_messages(saver, await saver.aget_tuple(config))] == [
                root.id, "assistant", "result",
            ]
            assert saver.get_tuple(config) is None
        finally:
            release.set()
    assert [m.id for m in checkpoint_messages(saver, saver.get_tuple(config))] == [root.id, "assistant", "result"]


async def test_sync_producer_can_wait_for_capacity_without_starving_loop(graph):
    saver, owner, _ = graph
    queue = ExecutionWrites(saver, *owner, max_count=1)
    release = Event()
    seen = []

    def enqueue():
        queue.submit_sync(lambda: seen.append("later"), retained=())
        queue.flush_sync()

    await queue.submit(lambda: release.wait(8), retained=())
    producer = asyncio.create_task(asyncio.to_thread(enqueue))
    try:
        await asyncio.sleep(0.02)
        assert not producer.done()
        with pytest.raises(RuntimeError, match="事件循环"):
            queue.flush_sync()
    finally:
        release.set()
    await asyncio.wait_for(producer, timeout=3)
    await queue.close()
    assert seen == ["later"]


async def test_cancel_scope_waits_for_accepted_writes(graph):
    saver, owner, _ = graph
    ready = asyncio.get_running_loop().create_future()
    release = Event()
    seen = []

    async def execute():
        async with saver.execution_connections(*owner):
            await saver.active_writes().submit(lambda: release.wait(8), retained=())
            await saver.active_writes().submit(lambda: seen.append(True), retained=())
            ready.set_result(ref(saver.active_writes()))
            await asyncio.Future()

    task = asyncio.create_task(execute())
    try:
        window = await ready
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen == [True]
    await asyncio.sleep(0)
    assert window() is None


async def test_pending_progress_materializes_only_at_read_boundaries(graph, monkeypatch):
    from app.services.infrastructure.rollout_context.checkpoint import graph_tail

    saver, owner, root = graph
    counts = []

    def ordered(slots):
        counts.append(len(slots))
        return sorted(slots)

    monkeypatch.setattr(graph_tail, "sorted", ordered, raising=False)
    async with saver.execution_connections(*owner):
        parent = await saver.aput(build_checkpoint_config(owner[1]), _checkpoint("1", [root]),
                                  {"source": "input"}, {"messages": "1"})
        await saver.aput_writes(parent, [(SCHEDULED, "first")], "task", "progress")
        first = await saver.aget_tuple(parent)
        assert first.pending_writes == [("task", SCHEDULED, "first")]
        counts.clear()
        for index in reversed(range(100)):
            await saver.aput_writes(parent, [("counter", index)], f"task-{index}", f"path-{index:03}")
            await saver.aput_writes(parent, [(SCHEDULED, index)], "task", "progress")
        assert counts == []
        latest = await saver.aget_tuple(parent)
        assert counts == [101]
        assert first.pending_writes == [("task", SCHEDULED, "first")]
        assert latest.pending_writes == [
            *((f"task-{i}", "counter", i) for i in range(100)), ("task", SCHEDULED, 0),
        ]
    assert saver.get_tuple(parent).pending_writes == latest.pending_writes


async def test_existing_parent_preserves_pending_paths_and_snapshot(graph):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    parent = saver.put(config, _checkpoint("1", [root]), {"source": "input"}, {"messages": "1"})
    first = AIMessage(id="first", content="旧增量")
    second = AIMessage(id="second", content="新增量")
    saver.put_writes(parent, [("messages", [first])], "task-z", "path-a")
    async with saver.execution_connections(*owner):
        loaded = await saver.aget_tuple(config)
        assert loaded.config == parent
        await saver.aput_writes(parent, [("messages", [second])], "task-a", "path-b")
        await saver.aput_writes(parent, [("messages", [first])], "task-z", "path-a")
        saved = await saver.aput(parent, _checkpoint("2"), {"source": "loop"}, {"messages": "2"})
        active = await saver.aget_tuple(saved)
        assert [m.id for m in checkpoint_messages(saver, active)] == [root.id, "first", "second"]
        active.checkpoint["channel_values"]["messages"].value[0].content = "污染"
        assert checkpoint_messages(saver, await saver.aget_tuple(saved))[0].content == root.content
        other = await saver.aget_tuple(parent)
        assert [task for task, _, _ in other.pending_writes] == ["task-z", "task-a"]
    assert [m.id for m in checkpoint_messages(saver, saver.get_tuple(saved))] == [root.id, "first", "second"]


async def test_inherited_anchor_rejects_invalid_group_coordinates(graph):
    saver, owner, root = graph
    storage = saver._storage.storage
    parent = saver.put(build_checkpoint_config(owner[1]), _checkpoint("1", [root]), {}, {"messages": "1"})
    path = storage.jsonl_path(owner[0], thread_id=owner[1])
    original = path.read_bytes()
    with pytest.raises(ValueError, match="ProjectionGroup size/ordinal 非法"):
        async with saver.execution_connections(*owner):
            assert (await saver.aget_tuple(parent)).config == parent
            # 模拟父消息加载后目录被破坏。只核对成员数无法发现越界的组坐标。
            with storage.write_connection(*owner) as connection:
                assert connection.execute(
                    "UPDATE item_catalog SET projection_manifest_json="
                    "json_set(projection_manifest_json,'$.projection_group',"
                    "json_object('ordinal',1,'size',1,'content_form','str')) WHERE item_sequence=1"
                ).rowcount == 1
                connection.commit()
            await saver.aput(parent, _checkpoint("2", [root, AIMessage(id="tail", content="新增")]), {}, {"messages": "2"})
    with storage.read_connection(*owner) as connection:
        assert connection.execute("SELECT checkpoint_id FROM checkpoints").fetchall() == [(parent["configurable"]["checkpoint_id"],)]
    assert path.read_bytes() == original


@pytest.mark.parametrize("channel", ["counter", "messages"])
async def test_graph_batch_failure_rolls_back_and_rejects_successors(graph, channel, monkeypatch):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    parent = saver.put(config, _checkpoint("1", [root]), {"source": "input"}, {"messages": "1"})
    completed = []
    monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
    path = saver._storage.storage.jsonl_path(owner[0], thread_id=owner[1])
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="重试内容不一致") as failure:
        async with saver.execution_connections(*owner):
            await saver.aget_tuple(config)
            for number in (1, 2):
                value = [AIMessage(id="same", content=str(number))] if channel == "messages" else number
                await saver.aput_writes(parent, [(channel, value)], "task", "same-slot")
            second = await saver.aput(parent, _checkpoint("2"), {}, {"messages": "2"})
            await saver.aput(second, _checkpoint("3"), {}, {"messages": "3"})
            queue = saver.active_writes()
            await queue.submit(lambda: completed.append(True), retained=())
    assert "task" in str(failure.value)
    assert not completed
    assert path.read_bytes() == before
    assert saver.get_tuple(config).config == parent
    assert queue._bytes == 0 and not queue._transferred
    assert saver.get_tuple(parent).pending_writes == []


async def test_execution_reads_committed_prefix_during_graph_commit(graph, monkeypatch):
    saver, owner, root = graph
    storage = saver._storage.storage
    config = build_checkpoint_config(owner[1])
    parent = saver.put(config, _checkpoint("1", [root]), {"source": "input"}, {"messages": "1"})
    started, release = Event(), Event()
    commit = storage._commit_connection

    def hold(connection):
        assert connection.in_transaction
        started.set()
        assert release.wait(8)
        commit(connection)

    monkeypatch.setattr(storage, "_commit_connection", hold)
    async with saver.execution_connections(*owner):
        await saver.aget_tuple(config)
        saver.active_writes().selection.item_sequence = 1
        await saver.aput_writes(parent, [("messages", [AIMessage(id="queued", content="新尾部")])], "task", "model")
        await saver.aput(parent, _checkpoint("2"), {"source": "loop"}, {"messages": "2"})
        try:
            assert await asyncio.to_thread(started.wait, 3)
            def read_prefix():
                with storage.open_read_snapshot(*owner, active_prefix=True) as snapshot:
                    return storage.read_items(*owner, snapshot=snapshot)

            prefix = await asyncio.wait_for(asyncio.to_thread(read_prefix), timeout=1)
            assert len(prefix) == 1
        finally:
            release.set()
    assert [item.item_sequence for item in storage.read_items(*owner)] == [1, 2]


@pytest.mark.parametrize("fail", [False, True])
async def test_stream_append_commits_preceding_graph_before_publishing(graph, source_seal_case, monkeypatch, fail):
    from contextlib import nullcontext

    from app.services.infrastructure.rollout_context.checkpoint.mutation.mutation_intents import (
        MutationIntentConsumptionRejected,
    )
    from app.services.orchestration.execution_step.stream_bindings import (
        CanonicalItemSink,
    )

    saver, owner, root = graph
    storage = saver._storage.storage
    config = build_checkpoint_config(owner[1])
    parent = saver.put(config, _checkpoint("1", [root]), {"source": "input"}, {"messages": "1"})
    path = storage.jsonl_path(owner[0], thread_id=owner[1])
    before = path.read_bytes()
    stream = AIMessage(id="display", content="独立的展示正文")
    items = tuple(LangChainMessageCodec().items_for_message(
        stream, item_sequence=1, message_id=stream.id, turn_id=source_seal_case.accepted["turn_id"],
        execution_id=source_seal_case.accepted["initial_execution_id"], timestamp="2026-12-27T00:00:00Z",
        model_call_id="display-call",
    ))
    published = []
    sink = CanonicalItemSink(saver, session_id=owner[0], thread_id=owner[1], checkpoint_ns="",
                             on_history_changed=published.append)
    commits = []
    commit = storage._commit_connection

    def observe(connection):
        assert not published
        commits.append(connection.execute("SELECT COUNT(*) FROM item_catalog").fetchone()[0])
        if fail:
            raise OSError("整批提交失败")
        commit(connection)

    with monkeypatch.context() as patch, (pytest.raises(MutationIntentConsumptionRejected, match="整批提交失败") if fail else nullcontext()):
        patch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
        patch.setattr(storage, "_commit_connection", observe)
        async with saver.execution_connections(*owner):
            await saver.aget_tuple(config)
            saver.active_writes().selection.item_sequence = 1
            await saver.aput_writes(parent, [("messages", [AIMessage(id="graph", content="图正文")])], "task", "model")
            await saver.aput(parent, _checkpoint("2"), {"source": "loop"}, {"messages": "2"})
            await saver.active_writes().submit(
                lambda *, writer_connection: writer_connection.execute("SELECT 1"),
                retained=(), metadata_only=True, on_committed=lambda: published.append("登记"),
            )
            await sink.append(items, context_selected=False)
    assert commits == [3]
    assert len(published) == (0 if fail else 2)
    if not fail:
        assert published[0] == "登记" and published[1].view_id
    with type(saver)(storage.sessions_dir) as cold:
        latest = cold.get_tuple(config)
        assert [m.id for m in checkpoint_messages(cold, latest)] == ([root.id] if fail else [root.id, "graph"])
        if fail:
            assert path.read_bytes() == before
            assert not latest.pending_writes
            # 失败回滚不能提前消费流的幂等键。
            await sink.append(items, context_selected=False)
            assert len(published) == 1


async def test_body_and_pending_share_rollback_boundary(graph, monkeypatch):
    saver, owner, root = graph
    config = build_checkpoint_config(owner[1])
    parent = saver.put(config, _checkpoint("1", [root]), {"source": "input"}, {"messages": "1"})
    storage = saver._storage.storage
    path = storage.jsonl_path(owner[0], thread_id=owner[1])
    before = path.read_bytes()
    failure = OSError("正文追加后提交失败")

    def interrupt(connection):
        assert connection.in_transaction
        assert path.stat().st_size > len(before)
        assert connection.execute("SELECT count(*) FROM pending_writes").fetchone() == (2,)
        raise failure

    with monkeypatch.context() as patch, pytest.raises(OSError) as caught:
        patch.setattr(storage, "_commit_connection", interrupt)
        async with saver.execution_connections(*owner):
            await saver.aget_tuple(config)
            await saver.aput_writes(parent, [("messages", [AIMessage(id="lost", content="丢弃")])], "task", "model")
            saved = await saver.aput(parent, _checkpoint("2"), {"source": "loop"}, {"messages": "2"})
            await saver.aput_writes(saved, [("counter", 1)], "next", "graph")
    assert caught.value is failure
    assert path.read_bytes() == before
    with type(saver)(storage.sessions_dir) as cold:
        latest = cold.get_tuple(config)
        assert latest.config == parent
        assert not latest.pending_writes
        assert [m.id for m in checkpoint_messages(cold, latest)] == [root.id]


async def test_sync_admission_counts_frozen_tool_storage_once_on_producer(graph):
    saver, owner, _ = graph
    tools = ({"tools": [{"name": "read"}]},)
    plan = ContextRequestPlan(*owner, "plan", (), tool_snapshot=tools)
    # 同一冻结实例只占一份容量，另一份独立快照的嵌套容器须另计。
    other = ContextRequestPlan(*owner, "other", (), tool_snapshot=tools)
    shared, separate = (plan, plan), (plan, other)
    tools = other.tool_snapshot
    extra = sys.getsizeof(other) + sys.getsizeof(other.plan_id) + sum(
        sys.getsizeof(value) for value in (tools, tools[0], tools[0]["tools"], tools[0]["tools"][0])
    )
    assert retained_bytes(separate) == retained_bytes(shared) + extra

    loop_thread = get_ident()
    measured = []

    class Body:
        __slots__ = ()

        def __sizeof__(self):
            measured.append(get_ident())
            return super().__sizeof__()

    queue = ExecutionWrites(saver, *owner, max_bytes=retained_bytes(separate))
    with pytest.raises(ValueError, match="超过容量"):
        await asyncio.to_thread(queue.submit_sync, lambda: None, retained=(plan, other, Body()))
    assert len(measured) == 1 and measured[0] != loop_thread
    assert queue.position == 0
    await asyncio.to_thread(queue.submit_sync, lambda: None, retained=separate)
    await queue.close()


@pytest.fixture
def frozen_graph_request(graph, source_seal_case):
    saver, owner, root = graph
    case = source_seal_case
    manager = case.manager()
    previous = [root, AIMessage(id="removed", content="旧消息")]
    parent = saver.put(build_checkpoint_config(owner[1]), _checkpoint("1", previous), {}, {"messages": "1"})

    def freeze(key, *, selected=None, registry=None, activation=None):
        contract = case.activation_contract(saver, plan_creation_idempotency_key=key, registry=registry)
        if activation is not None:
            contract["activation_snapshot"] = activation
        return saver.freeze_context_for_provider(
            *owner, turn_id=case.accepted["turn_id"], execution_id=case.accepted["initial_execution_id"],
            plan_creation_idempotency_key=key, seal_idempotency_key=f"seal:{key}",
            context_source_manager=manager,
            tool_set_supplier=lambda: selected or ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
            **case.wire_contract("source-contract", "chat_completions"),
            **contract,
        )

    return parent, freeze


@pytest.mark.parametrize("rewrite", [False, True])
async def test_graph_rewrite_invalidates_frozen_prefix_before_writer_catches_up(graph, frozen_graph_request, rewrite):
    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    release = Event()
    async with saver.execution_connections(*owner):
        queue = saver.active_writes()
        loaded = await saver.aget_tuple(parent)
        initial = await asyncio.to_thread(freeze, "initial")
        await asyncio.to_thread(saver.seal_context_for_provider, initial)
        original = queue.selection.origin
        assert original is not None
        messages = checkpoint_messages(saver, loaded)
        next_messages = list(messages[:1] if rewrite else messages)
        next_messages.extend([
            AIMessage(id="call", content="", tool_calls=[{"id": "read", "name": "read", "args": {}}],
                      response_metadata={"model_call_id": "read-call"}),
            ToolMessage(id="result", name="read", content="返回", tool_call_id="read"),
        ])
        await queue.submit(lambda: release.wait(8), retained=())
        try:
            saved = await saver.aput(parent, _checkpoint("2", next_messages), {"source": "loop"}, {"messages": "2"})
            assert saver.get_tuple(build_checkpoint_config(owner[1])).config == parent
            active_origin = queue.selection.origin
        finally:
            release.set()
        await queue.graph.refresh_selection()
        reusable = queue.graph.claim_fresh_checkpoint(
            saved["configurable"]["checkpoint_id"], initial.execution_id,
        )
        assert reusable is not rewrite
        assert active_origin == (None if rewrite else original)


async def test_turn_activation_reuses_only_the_adopted_resource_projection(graph, frozen_graph_request, tmp_path):
    from dataclasses import replace

    from app.services.infrastructure.resource_platform.registry.semantic_registry import (
        ResourceRegistry,
    )
    from tests.support.gateway_skill_sources import published_plugin_catalog

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    registry = ResourceRegistry()
    published_plugin_catalog(tmp_path, registry, "gateway_0123456789abcdef0123456789abcdef", "1")
    async with saver.execution_connections(*owner):
        await saver.aget_tuple(parent)
        first = await asyncio.to_thread(freeze, "first", registry=registry)
        await asyncio.to_thread(saver.seal_context_for_provider, first)
        refs = first.request.projection.resource_refs
        assert refs
        skills = first.source_manager.frozen_skill_catalog()
        assert skills.plugin_refs
        warm = await asyncio.to_thread(freeze, "warm", activation=first.activation)
        assert warm.request.projection.resource_refs is refs
        assert warm.source_manager.frozen_skill_catalog() is skills

        # 冷读出的等值快照仍须重新映射，未采用的试算不能替换已采用目录。
        preview = await asyncio.to_thread(freeze, "preview", activation=replace(first.activation))
        assert preview.request.projection.resource_refs == refs
        assert preview.request.projection.resource_refs is not refs
        assert preview.source_manager.frozen_skill_catalog() is not skills
        retry = await asyncio.to_thread(freeze, "retry", activation=first.activation)
        assert retry.request.projection.resource_refs is refs
        assert retry.source_manager.frozen_skill_catalog() is skills


async def test_external_notice_inside_provisional_tail_reaches_next_selection(graph, frozen_graph_request, monkeypatch):
    from app.prompting import internal_message_factory
    from app.services.infrastructure.rollout_context.runtime.context_sources.runtime_state import (
        runtime_context_decision,
    )

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    async with saver.execution_connections(*owner):
        loaded = await saver.aget_tuple(parent)
        initial = await asyncio.to_thread(freeze, "initial")
        await asyncio.to_thread(saver.seal_context_for_provider, initial)
        message = internal_message_factory.build(kind="checkpoint_reminder", control="外部发布的提醒")
        notice = runtime_context_decision(
            *owner, message, source_id="task:test", item_id="item-rmsg_external", context_mode="event",
        )
        await asyncio.to_thread(saver.consume_mutation_intent, notice)
        # 工具组仍在内存，预分配位置已超过提醒的真实序号，不能依靠最大序号判断前缀未变。
        monkeypatch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
        messages = [*checkpoint_messages(saver, loaded),
                    AIMessage(id="call", content="", tool_calls=[{"id": "read", "name": "read", "args": {}}],
                              response_metadata={"model_call_id": "read-call"}),
                    ToolMessage(id="result", name="read", content="返回", tool_call_id="read")]
        await saver.aput(parent, _checkpoint("2", messages), {"source": "loop"}, {"messages": "2"})
        queue = saver.active_writes()
        assert queue.selection.item_sequence > initial.item_sequence + 1
        assert notice.item_id not in queue.selection.known_items_by_id
        for key in ("next", "following"):
            prepared = await asyncio.to_thread(freeze, key)
            ids = [item.item_id for item in prepared.selected_items]
            assert ids.count(notice.item_id) == 1
            assert ids.count("item-result") == 1
            await asyncio.to_thread(saver.seal_context_for_provider, prepared)


async def test_active_prefix_reuses_refs_and_compiles_after_closing_snapshot(graph, frozen_graph_request, monkeypatch):
    from app.services.infrastructure.rollout_context.checkpoint.seal import preparation

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    async with saver.execution_connections(*owner):
        await saver.aget_tuple(parent)
        initial = await asyncio.to_thread(freeze, "initial")
        await asyncio.to_thread(saver.seal_context_for_provider, initial)
        active = saver.active_writes().selection.previous
        snapshots = []
        compose = saver._compose_committed_context_plan
        compile_prefix = preparation.compile_prefix_context

        def record(snapshot, **kwargs):
            snapshots.append(snapshot)
            return compose(snapshot, **kwargs)

        def compile_once(*args, **kwargs):
            assert len(snapshots) == 1 and snapshots[0].closed
            return compile_prefix(*args, **kwargs)

        monkeypatch.setattr(saver, "_compose_committed_context_plan", record)
        monkeypatch.setattr(preparation, "compile_prefix_context", compile_once)
        next_request = await asyncio.to_thread(freeze, "next")
        # 当前只有一次用户输入，整份请求都要保留。试算不得另投影或重估相同正文。
        assert next_request.compaction_item_ids() == ()
        assert next_request.project_retained_input(None) is next_request.request
        refs = {ref.ref_id: ref for ref in active.refs if ref.ref_type == "canonical_item"}
        current = [ref for ref in next_request.plan.refs if ref.ref_type == "canonical_item"]
        assert len(current) == len(refs) > 0 and all(ref is refs[ref.ref_id] for ref in current)

        assemblies = saver._storage.assemblies
        read_cut = assemblies._read_source_cut_frontiers
        cuts = []

        def record_cut(connection, assembly_id, **kwargs):
            cuts.append(assembly_id)
            return read_cut(connection, assembly_id, **kwargs)

        monkeypatch.setattr(assemblies, "_read_source_cut_frontiers", record_cut)
        await asyncio.to_thread(saver.seal_context_for_provider, next_request)
    assert cuts.count(active.assembly_id) == 1


@pytest.mark.parametrize("damage", ["included", "description", "missing", "type", "blob"])
async def test_seal_rechecks_inherited_selection_before_commit(graph, frozen_graph_request, damage):
    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    with pytest.raises(RuntimeError, match="context assembly selection manifest"):
        async with saver.execution_connections(*owner):
            await saver.aget_tuple(parent)
            first = await asyncio.to_thread(freeze, "initial")
            await asyncio.to_thread(saver.seal_context_for_provider, first)
            pending = await asyncio.to_thread(freeze, "next")
            previous = saver.active_writes().selection.previous
            ordinal = next(e.plan_ordinal for e in previous.selection if e.ref.ref_type == "canonical_item")
            # 在准备与实际写入之间破坏前驱，不能把错误的采用状态带入新请求。
            with saver._storage.storage.write_connection(*owner) as connection:
                target = (
                    " WHERE plan_ordinal=? AND seal_sequence="
                    "(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=?)"
                )
                sql = {
                    "included": "UPDATE context_assembly_selection_uses SET included=1-included" + target,
                    "description": (
                        "UPDATE context_assembly_selection_descriptions SET content_hash='changed' "
                        "WHERE description_id=(SELECT description_id FROM context_assembly_selection_uses" + target + ")"
                    ),
                    "missing": "DELETE FROM context_assembly_selection_uses" + target,
                    "type": "UPDATE context_assembly_selection_uses SET included=1.5" + target,
                    "blob": "UPDATE context_assembly_selection_uses SET included=x'31'" + target,
                }[damage]
                changed = connection.execute(sql, (ordinal, previous.assembly_id))
                assert changed.rowcount == 1
                connection.commit()
            await asyncio.to_thread(saver.seal_context_for_provider, pending)
    with saver._storage.storage.read_connection(*owner) as connection:
        assert connection.execute("SELECT assembly_id FROM context_assemblies").fetchall() == [(previous.assembly_id,)]


async def test_graph_rewrite_rejects_request_frozen_before_new_head(graph, frozen_graph_request):
    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    with pytest.raises(RuntimeError, match="source-mismatch"):
        async with saver.execution_connections(*owner):
            loaded = await saver.aget_tuple(parent)
            initial = await asyncio.to_thread(freeze, "initial")
            await asyncio.to_thread(saver.seal_context_for_provider, initial)
            stale = await asyncio.to_thread(freeze, "stale")
            assert "item-removed" in {item.item_id for item in stale.selected_items}
            messages = checkpoint_messages(saver, loaded)
            saved = await saver.aput(parent, _checkpoint("2", messages[:1]), {"source": "loop"}, {"messages": "2"})
            await saver.flush_writes()
            assert saver.get_tuple(build_checkpoint_config(owner[1])).config == saved
            await asyncio.to_thread(saver.seal_context_for_provider, stale)
    assert saver.find_sealed_context_for_provider_creation(*owner, plan_creation_idempotency_key="stale") is None


def test_graph_rewrite_rejects_first_request_frozen_before_new_head(graph, frozen_graph_request):
    saver, owner, root = graph
    parent, freeze = frozen_graph_request
    stale = freeze("stale")
    assert "item-removed" in {item.item_id for item in stale.selected_items}
    saver.put(parent, _checkpoint("2", [root]), {"source": "loop"}, {"messages": "2"})
    with saver._storage.storage.read_connection(*owner) as connection:
        assert connection.execute(
            "SELECT branch.last_context_rewrite_sequence=checkpoint.control_sequence, member.context_selected "
            "FROM branches branch JOIN checkpoints checkpoint ON branch.head_checkpoint_id=checkpoint.checkpoint_id "
            "JOIN context_view_items member ON member.view_id=branch.head_view_id "
            "WHERE branch.branch_id=? AND member.item_id='item-removed'", (stale.selection_origin[0],),
        ).fetchone() == (1, 0)
    with pytest.raises(RuntimeError, match="source-mismatch"):
        saver.seal_context_for_provider(stale)
    assert saver.find_sealed_context_for_provider_creation(*owner, plan_creation_idempotency_key="stale") is None


async def test_seal_reuses_only_live_frozen_prefix_bytes(graph, frozen_graph_request, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from app.services.infrastructure.rollout_context.checkpoint import write_queue

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=({"name": "read", "description": "说明"},))

    def seal(key):
        return saver.seal_context_for_provider(freeze(key, selected=tools))["snapshot"]

    async with saver.execution_connections(*owner):
        queue = saver.active_writes()
        loaded = await saver.aget_tuple(parent)
        await asyncio.to_thread(seal, "first")
        previous = await asyncio.to_thread(seal, "second")
        await queue.flush()
        messages = list(checkpoint_messages(saver, loaded))
        messages.extend([
            AIMessage(id="call", content="", tool_calls=[{"id": "read", "name": "read", "args": {}}],
                      response_metadata={"model_call_id": "read-call"}),
            ToolMessage(id="result", name="read", content="返回", tool_call_id="read"),
        ])
        await saver.aput(parent, _checkpoint("2", messages), {"source": "loop"}, {"messages": "2"})
        await queue.flush()
        visited = set()

        def observe(item):
            visited.add(id(item))
            return sys.getsizeof(item)

        # 即便 getsizeof 被 seen 跳过，逐一取旧对象地址也会让每轮计量随历史增长。
        inspected = set()

        def observe_address(item):
            inspected.add(id(item))
            return id(item)

        with monkeypatch.context() as patch:
            patch.setattr(write_queue, "sys", SimpleNamespace(getsizeof=observe))
            patch.setattr(write_queue, "id", observe_address, raising=False)
            current = await asyncio.to_thread(seal, "third")
        await queue.flush()
        assert id(previous.seal_binding.prefix.state.frames[0]) not in inspected
        assert id(previous.selection.local_index.canonical[0]) not in inspected
        assert id(current.selection.local_index.canonical[-1]) in inspected
        assert id(object.__getattribute__(previous, "tool_snapshot")[0]) not in visited
        assert all(id(entry) not in visited for entry in previous.selection if entry.ref.ref_type == "canonical_item")
        assert id(current.seal_binding.prefix.state.frames[-1]) in visited
        # 跨执行不继承在途额度。只有同一份深冻结工具定义可以省掉再次遍历。
        from app.domain.itemized.hashing import freeze_item_value

        frozen_tools = tuple(freeze_item_value(tool) for tool in tools.tools)
        parent_snapshot = replace(previous, tool_snapshot=frozen_tools)
        child_snapshot = replace(current, tool_snapshot=frozen_tools)
        fresh = ExecutionWrites(saver, *owner)
        _, measured, _ = fresh._sync_size((parent_snapshot,))
        fresh.predecessor = SimpleNamespace(
            snapshot=parent_snapshot, history_bytes=measured.size, tool_sizes=measured.tools,
        )
        visited.clear()
        with monkeypatch.context() as patch:
            patch.setattr(write_queue, "sys", SimpleNamespace(getsizeof=observe))
            width, shared, inherited = fresh._sync_size((child_snapshot,))
        assert inherited is None and shared.tools is measured.tools
        assert id(frozen_tools[0]) not in visited
        assert width == fresh._sync_size((replace(child_snapshot, tool_snapshot=child_snapshot.tool_snapshot),))[0]
        await fresh.close()
        # 只沿仍存活的执行级激活复用；模型调用外壳、独立副本和新的引用都要重新计量。
        activation = replace(queue.selection.activation)
        call = replace(activation, snapshot_kind="model_call", parent=activation, model_call_id="new")
        changed = replace(activation, activation_snapshot_id="changed")
        accounting = ExecutionWrites(saver, *owner)
        await asyncio.to_thread(accounting.submit_sync, lambda: None, retained=(previous, activation))
        await accounting.flush()
        visited.clear()
        with monkeypatch.context() as patch:
            patch.setattr(write_queue, "sys", SimpleNamespace(getsizeof=observe))
            warm_size = accounting._sync_size((current, call, previous))[0]
            changed_size = accounting._sync_size((current, changed, previous))[0]
        assert id(activation) not in visited
        assert {id(call), id(changed)} <= visited
        assert warm_size == retained_bytes((current, call, previous))
        assert changed_size == retained_bytes((current, changed, previous))
        lifetime = ref(activation)
        del activation, call
        assert lifetime() is None
        assert accounting._sync_size((current, changed))[0] == retained_bytes((current, changed))
        await accounting.close()
        # 工具目录独立重建时，只重新计量新目录，不能丢掉仍相同的历史前缀。
        refreshed = replace(current, tool_snapshot=current.tool_snapshot)
        assert object.__getattribute__(refreshed, "tool_snapshot")[0] is not object.__getattribute__(current, "tool_snapshot")[0]
        visited.clear()
        with monkeypatch.context() as patch:
            patch.setattr(write_queue, "sys", SimpleNamespace(getsizeof=observe))
            refreshed_size = queue._sync_size((refreshed, current))[0]
        assert refreshed_size == retained_bytes((refreshed, current))
        assert id(object.__getattribute__(refreshed, "tool_snapshot")[0]) in visited
        assert id(current.seal_binding.prefix.state.frames[0]) not in visited
        payload = (current, previous)
        size = retained_bytes(payload)
        # 后一笔直接保留前一份快照，前一笔只有自己的元组容器仍独占容量。
        release = Event()
        sharing = ExecutionWrites(saver, *owner, max_bytes=size + sys.getsizeof((previous,)))
        try:
            await asyncio.to_thread(sharing.submit_sync, lambda: release.wait(8), retained=(previous,))
            await asyncio.wait_for(asyncio.to_thread(sharing.submit_sync, lambda: None, retained=payload), 1)
            assert sharing._bytes == sharing._max_bytes
        finally:
            release.set()
            await sharing.close()
        assert sharing._bytes == 0
        # 只差一字节仍须拒绝。独立副本不能复用旧地址，也不能由计量器保活。
        limited = ExecutionWrites(saver, *owner, max_bytes=size - 1)
        await asyncio.to_thread(limited.submit_sync, lambda: None, retained=(previous,))
        with pytest.raises(ValueError, match="超过容量"):
            await asyncio.to_thread(limited.submit_sync, lambda: None, retained=payload)
        await limited.close()
        assert queue._sync_size(payload)[0] == size
        other = replace(current)
        lifetime = ref(other)
        monkeypatch.setattr(write_queue, "_BATCH_INTERVAL_SECONDS", 60)
        await asyncio.to_thread(queue.submit_sync, lambda: None, retained=(other, previous))
        assert queue._bytes == retained_bytes((other, previous))
        await queue.flush()
        del other
        assert lifetime() is None
    assert queue._prefix_size is None


async def test_unsent_close_waits_for_prior_adoption_without_inheriting_it(graph, frozen_graph_request):
    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    release = Event()

    async def seal(key):
        return await asyncio.to_thread(saver.seal_context_for_provider, await asyncio.to_thread(freeze, key))

    async with saver.execution_connections(*owner):
        await saver.aget_tuple(parent)
        first = (await seal("a"))["snapshot"]
        saver.register_model_call(owner[0], thread_id=owner[1], execution_id=first.execution_id,
            model_call_id=first.model_call_id, attempt=1, provider="source-contract", assembly_id=first.assembly_id)
        saver.update_model_call_outcome(owner[0], thread_id=owner[1], model_call_id=first.model_call_id,
                                        outcome="completed", dispatch_state="completed", provider_received=True)
        queue = saver.active_writes()
        await queue.submit(lambda: release.wait(8), retained=())
        try:
            abandoned = (await seal("b"))["snapshot"]
            await asyncio.to_thread(saver.close_unsent_assembly, abandoned)
            assert queue.selection.origin is None
        finally:
            release.set()
        following = (await seal("c"))["snapshot"]
        assert following.seal_binding.previous_assembly_id == first.assembly_id
        assert following.seal_binding.prefix.state.epoch == first.seal_binding.prefix.state.epoch
    cold = saver.get_context_assembly(*owner, assembly_id=following.assembly_id)
    assert cold.seal_binding.previous_assembly_id == first.assembly_id


@pytest.mark.parametrize("status", [200, 401, 502, None])
async def test_reception_survives_failed_outcome_independently_of_registration(
    graph, frozen_graph_request, status, monkeypatch, direct_proxy_routes,
):
    import httpx

    from app.agents.providers import provider_http_client as provider
    from app.agents.sealed_assembly_dispatch import sealed_assembly_dispatch_scope
    from app.core.execution_admission_context import require_current_execution_admission
    from app.services.orchestration.execution_step.model_call import (
        StepModelCallAdapter,
    )

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    admission = require_current_execution_admission(langgraph_thread_id=owner[1])
    adapter = StepModelCallAdapter(
        checkpointer=saver, session_id=owner[0], thread_id=owner[1], job_id=admission.job_id, checkpoint_ns="",
    )
    sent = []

    def receive(request):
        sent.append(request)
        if status is None:
            raise httpx.ConnectError("建连失败", request=request)
        return httpx.Response(status, json={})

    def authorize():
        if sent:
            raise RuntimeError("来源已撤回")

    def confirmed():
        with saver._storage.storage.open_read_snapshot(*owner) as read:
            return saver.has_confirmed_dispatch(sealed["snapshot"], read)

    monkeypatch.setattr(provider, "model_stream_async_transport", lambda _: httpx.MockTransport(receive))
    client = provider.build_provider_http_handler(is_async=True, routes=direct_proxy_routes, no_auth=True)
    async with client.client, saver.execution_connections(*owner):
        await saver.aget_tuple(parent)
        prepared = await asyncio.to_thread(freeze, "first")
        sealed = await asyncio.to_thread(saver.seal_context_for_provider, prepared)
        call = sealed["dispatch_ref"].callback_model_call_id
        await adapter.register(call, 1, "test-provider")
        await saver.flush_writes()
        assert not confirmed()
        with sealed_assembly_dispatch_scope(
            sealed["dispatch_ref"], sealed["snapshot"], resource_refs=sealed["resource_refs"],
            provider_params=sealed["provider_params"], wire_request=sealed["wire_request"],
            delivery=sealed["delivery"], authorize_send=authorize,
        ):
            if status is None:
                with pytest.raises(RuntimeError, match="来源已撤回"):
                    await client.post("https://provider.invalid/responses", json={"input": []})
            else:
                await client.client.post("https://provider.invalid/responses", json={"input": []})
        assert len(sent) == 1
        assert confirmed() is (status == 200)
        await adapter.update_outcome(call, "failed")
    assert confirmed() is (status == 200)
    with saver._storage.storage.open_read_snapshot(*owner) as read:
        assert read.connection.execute(
            "SELECT provider_received FROM model_calls WHERE model_call_id=?", (call,),
        ).fetchone() == ({200: 1, None: 0}.get(status),)


async def test_encoding_belongs_to_adopted_wire_and_live_dispatch(graph, frozen_graph_request):
    from contextvars import copy_context

    from pydantic import ValidationError
    from pydantic_core import to_json

    from app.agents.sealed_assembly_dispatch import (
        begin_provider_encoding,
        read_sealed_provider_request,
        sdk_history,
        sealed_assembly_dispatch_scope,
    )
    from app.domain.itemized.hashing import freeze_item_value

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    adapter = ("messages", "openai", "source-contract")

    async with saver.execution_connections(*owner):
        await saver.aget_tuple(parent)
        prepared = await asyncio.to_thread(freeze, "first")
        sealed = await asyncio.to_thread(saver.seal_context_for_provider, prepared)
        projections = saver.active_writes().selection.projections
        with sealed_assembly_dispatch_scope(
            sealed["dispatch_ref"], sealed["snapshot"], resource_refs=sealed["resource_refs"],
            provider_params=sealed["provider_params"], wire_request=sealed["wire_request"],
        ):
            payload = read_sealed_provider_request(
                invocation_purpose="agent", profile=prepared.wire_profile, params=sealed["provider_params"],
                frozen_history=True,
            )
            history = payload["messages"]
            assert history is prepared.request.wire_request["messages"]
            assert begin_provider_encoding(adapter, freeze_item_value(list(history))) is None
            cold = begin_provider_encoding(adapter, history)
            assert cold is not None and cold.offset == 0
            block = to_json(sdk_history(history))[1:-1]
            assert await asyncio.to_thread(cold.publish, block)
            retry = begin_provider_encoding(adapter, history)
            assert retry.offset == len(history) and retry.blocks == (block,)
            inherited = copy_context()
        assert not inherited.run(retry.publish, b"")
        assert inherited.run(begin_provider_encoding, adapter, history) is None
        retry.close()
        assert projections.encoded_bytes > len(block) and not retry.blocks
        # 冷建交付的对象可写；它和随后消费者取得的副本都不能串改已采用的消息。
        original = sealed["messages"][0].content
        sealed["messages"][0].content = "调用方改写"
        next_request = await asyncio.to_thread(freeze, "second")
        reused = next_request.request.projection.messages[0]
        assert reused is prepared.request.projected_prefix.messages[0]
        assert reused.content == original
        with pytest.raises(ValidationError, match="frozen_instance"):
            reused.content = "尝试改写复用前缀"
        reused.model_copy().content = "只改自己的外壳"
        assert reused.content == original
    assert projections.retained_bytes == 0


async def test_usage_suffix_skips_only_proven_unchanged_history(graph, frozen_graph_request, monkeypatch):
    from app.agents.providers.request_budget import estimate_wire_input_suffix
    from app.domain.itemized import assembly_snapshot
    from app.domain.itemized.hashing import extend_frozen_history

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    async with saver.execution_connections(*owner):
        loaded = await saver.aget_tuple(parent)
        prepared = await asyncio.to_thread(freeze, "initial")
        sealed = await asyncio.to_thread(saver.seal_context_for_provider, prepared)
        previous = sealed["wire_request"]
        messages = list(checkpoint_messages(saver, loaded))
        messages.extend([
            AIMessage(id="call", content="", tool_calls=[{"id": "read", "name": "read", "args": {}}],
                      response_metadata={"model_call_id": "read-call"}),
            ToolMessage(id="result", name="read", content="返回", tool_call_id="read"),
        ])
        await saver.aput(parent, _checkpoint("2", messages), {"source": "loop"}, {"messages": "2"})
        history = previous["messages"]

        def suffix(request):
            return sealed["snapshot"].request_array_suffix("messages", request, previous_request=previous)

        def compare(old, new, **kwargs):
            assert old is not history
            return zip(old, new, **kwargs)

        with monkeypatch.context() as guard:
            guard.setattr(saver._storage.executions, "reported_input_tokens", lambda *args, **kwargs: 300)
            guard.setattr(assembly_snapshot, "zip", compare, raising=False)
            request = (await asyncio.to_thread(freeze, "next")).request
            current = request.wire_request
            tail = current["messages"][len(history):]
            assert len(tail) == 2
            assert request.input_estimate == estimate_wire_input_suffix({"messages": tail}, input_tokens=300)
            assert suffix({**current, "model": "changed"}) is None
        rebuilt = extend_frozen_history(None, current["messages"])
        assert suffix({**current, "messages": rebuilt}) == {"messages": tail}
        changed = extend_frozen_history(None, [{"role": "user", "content": "改写"}, *history[1:]])
        assert suffix({**previous, "messages": changed}) is None


async def test_queued_frame_index_visits_only_appended_frames_after_view_binding(graph, frozen_graph_request, monkeypatch):
    from app.domain.itemized.epoch.prefix_epoch import ProviderProfileItemFrame
    from app.services.infrastructure.rollout_context.assembly import sealing

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    visits = []
    build = sealing.adopted_frames
    item_ids = ProviderProfileItemFrame.item_ids

    def observe(snapshot, inherited):
        seen = []

        def record(frame):
            ids = item_ids(frame)
            seen.extend(ids)
            return ids

        with monkeypatch.context() as patch:
            patch.setattr(ProviderProfileItemFrame, "item_ids", record)
            result = build(snapshot, inherited)
        visits.append(seen)
        return result

    monkeypatch.setattr(sealing, "adopted_frames", observe)
    async with saver.execution_connections(*owner):
        loaded = await saver.aget_tuple(parent)
        messages = list(checkpoint_messages(saver, loaded))
        await asyncio.to_thread(saver.seal_context_for_provider, await asyncio.to_thread(freeze, "first"))
        for step in ("2", "3"):
            messages.extend([
                AIMessage(id=f"call-{step}", content="", response_metadata={"model_call_id": f"read-{step}"},
                          tool_calls=[{"id": step, "name": "read", "args": {}}]),
                ToolMessage(id=f"result-{step}", name="read", content=f"结果 {step}", tool_call_id=step),
            ])
            # 让采用先于检查点落盘，提交时必然需要绑定新的历史视图。
            release = Event()
            await saver.active_writes().submit(lambda release=release: release.wait(15), retained=())
            try:
                parent = await saver.aput(parent, _checkpoint(step, messages), {"source": "loop"}, {"messages": step})
                prepared = await asyncio.to_thread(freeze, step)
                await asyncio.to_thread(saver.seal_context_for_provider, prepared)
            finally:
                release.set()
            await saver.active_writes().flush()
    assert len(visits) == 3
    assert visits[-1] == ["item-call-3", "item-result-3"]


@pytest.mark.parametrize("fail", [False, True])
async def test_queued_adoption_commits_graph_and_selection_together(graph, frozen_graph_request, monkeypatch, fail):
    from contextlib import nullcontext

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    storage = saver._storage.storage
    path = storage.jsonl_path(owner[0], thread_id=owner[1])
    release = Event()
    commits = []
    commit = storage._commit_connection

    def observe(connection):
        commits.append(connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone()[0])
        if fail and commits[-1] == 2:
            raise OSError("封存事务失败")
        commit(connection)

    with pytest.raises(OSError, match="封存事务失败") if fail else nullcontext():
        async with saver.execution_connections(*owner):
            loaded = await saver.aget_tuple(parent)
            await asyncio.to_thread(saver.seal_context_for_provider, await asyncio.to_thread(freeze, "first"))
            before = path.read_bytes()
            monkeypatch.setattr(storage, "_commit_connection", observe)
            await saver.active_writes().submit(lambda: release.wait(15), retained=())
            try:
                messages = [*checkpoint_messages(saver, loaded), AIMessage(id="added", content="新增正文")]
                next_config = await saver.aput(parent, _checkpoint("2", messages), {"source": "loop"}, {"messages": "2"})
                prepared = await asyncio.to_thread(freeze, "second")
                await asyncio.to_thread(saver.seal_context_for_provider, prepared)
            finally:
                release.set()
    assert commits == [2]
    with type(saver)(storage.sessions_dir) as cold:
        assert cold.get_tuple(build_checkpoint_config(owner[1])).config == (parent if fail else next_config)
        assert (path.read_bytes() == before) is fail
        with cold._storage.storage.read_connection(*owner) as connection:
            assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (1 if fail else 2,)


@pytest.mark.parametrize("corrupt", [False, True])
async def test_adopted_graph_tail_uses_committed_item_positions_on_cold_read(graph, frozen_graph_request, corrupt):
    from contextlib import nullcontext

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    release = Event()

    def seal(key):
        return saver.seal_context_for_provider(freeze(key))["snapshot"]

    def damage_position():
        with saver._storage.storage.write_connection(*owner) as connection:
            changed = connection.execute(
                "UPDATE context_assembly_selection_descriptions SET ref_item_sequence=ref_item_sequence-1 "
                "WHERE ref_id='item-result'",
            )
            assert changed.rowcount == 1
            connection.commit()

    with pytest.raises(RuntimeError, match="前驱 Item 位置不一致") if corrupt else nullcontext():
        async with saver.execution_connections(*owner):
            queue = saver.active_writes()
            loaded = await saver.aget_tuple(parent)
            await asyncio.to_thread(seal, "first")
            messages = list(checkpoint_messages(saver, loaded))
            # 普通输出随检查点入库，活动工具组只预估声明和结果的位置。
            messages.extend([
                AIMessage(id="interleaved", content="正在读取"),
                AIMessage(id="call", content="", tool_calls=[{"id": "read", "name": "read", "args": {}}],
                          response_metadata={"model_call_id": "read-call"}),
                ToolMessage(id="result", name="read", content="返回", tool_call_id="read"),
            ])
            await queue.submit(lambda: release.wait(15), retained=())
            try:
                await saver.aput(parent, _checkpoint("2", messages), {"source": "loop"}, {"messages": "2"})
                second = await asyncio.to_thread(seal, "second")
                if corrupt:
                    await queue.submit(damage_position, retained=())
                third = await asyncio.to_thread(seal, "third")
            finally:
                release.set()
    if corrupt:
        with saver._storage.storage.read_connection(*owner) as connection:
            assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == (2,)
            assert connection.execute(
                "SELECT 1 FROM context_assemblies WHERE assembly_id=?", (third.assembly_id,),
            ).fetchone() is None
        return
    with type(saver)(saver._storage.storage.sessions_dir) as cold:
        positions = {item.item_id: item.item_sequence for item in cold.read_canonical_items(*owner)}
        for snapshot in (second, third):
            estimated = next(ref.item_sequence for ref in snapshot.refs if ref.ref_id == "item-result")
            assert estimated + 1 == positions["item-result"]
            restored = cold.get_context_assembly(*owner, assembly_id=snapshot.assembly_id)
            refs = {ref.ref_id: ref.item_sequence for ref in restored.refs if ref.ref_type == "canonical_item"}
            assert "item-result" in refs
            assert refs == {item_id: positions[item_id] for item_id in refs}


async def test_adoption_rejects_forged_committed_item_position(graph, frozen_graph_request, monkeypatch):
    from dataclasses import replace

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    assemblies = saver._storage.assemblies
    seal = assemblies.seal_context_assembly

    def forge(session, thread, snapshot, **kwargs):
        original = next(ref for ref in snapshot.refs if ref.ref_type == "canonical_item")
        changed = replace(original, item_sequence=original.item_sequence + 1)
        forged = replace(
            snapshot, refs=tuple(changed if ref == original else ref for ref in snapshot.refs),
            selection=tuple(replace(entry, ref=changed) if entry.ref == original else entry for entry in snapshot.selection),
        )
        return seal(session, thread, forged, **kwargs)

    with pytest.raises(RuntimeError, match="已提交 Item 位置不一致"):
        async with saver.execution_connections(*owner):
            await saver.aget_tuple(parent)
            first = await asyncio.to_thread(freeze, "initial")
            before = (await asyncio.to_thread(saver.seal_context_for_provider, first))["snapshot"]
            monkeypatch.setattr(assemblies, "seal_context_assembly", forge)
            pending = await asyncio.to_thread(freeze, "next")
            await asyncio.to_thread(saver.seal_context_for_provider, pending)
    with saver._storage.storage.read_connection(*owner) as connection:
        assert connection.execute("SELECT assembly_id FROM context_assemblies").fetchall() == [(before.assembly_id,)]


async def test_adopted_wire_budget_reuses_only_adopted_history(graph, frozen_graph_request, monkeypatch):
    from app.agents.providers import request_budget
    from app.domain.context_compaction import ModelCapacity

    saver, owner, _ = graph
    parent, freeze = frozen_graph_request
    async with saver.execution_connections(*owner):
        loaded = await saver.aget_tuple(parent)
        first = await asyncio.to_thread(freeze, "first")
        await asyncio.to_thread(saver.seal_context_for_provider, first)
        prior = first.request.wire_request["messages"]
        messages = [*checkpoint_messages(saver, loaded),
                    AIMessage(id="call", content="", tool_calls=[{"id": "read", "name": "read", "args": {}}],
                              response_metadata={"model_call_id": "read-call"}),
                    ToolMessage(id="result", name="read", content="返回", tool_call_id="read")]
        await saver.aput(parent, _checkpoint("2", messages), {"source": "loop"}, {"messages": "2"})
        observed = []
        render = request_budget._render_visible_input

        def track(body):
            observed.extend(body.get("input", body.get("messages", ())))
            return render(body)

        with monkeypatch.context() as guard:
            guard.setattr(request_budget, "_render_visible_input", track)
            prepared = await asyncio.to_thread(freeze, "again")
            next_request = prepared.request
        assert observed == next_request.wire_request["messages"][len(prior):]
        assert len(observed) == 2
        assert next_request.input_estimate == request_budget.estimate_wire_input(next_request.wire_request)
        retained = await asyncio.to_thread(prepared.project_retained_input, None)
        assert prepared.compaction_item_ids() == () and retained is next_request
        assert retained.budget(ModelCapacity()).estimate == request_budget.estimate_wire_input(retained.wire_request)
        saver.active_writes().selection.projections.clear()
        rebuilt = (await asyncio.to_thread(freeze, "rebuilt")).request
        assert rebuilt.input_estimate == next_request.input_estimate


def test_frozen_channel_materializes_independent_messages_across_turns():
    from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
        FrozenChannel,
    )

    call = AIMessage(content="", id="a", tool_calls=[{"name": "run", "args": {"value": [2**80]}, "id": "call"}])
    tool = ToolMessage(content="ok", id="b", tool_call_id="call", response_metadata={"refs": [{"id": "original"}]})
    previous = FrozenChannel.freeze((1,), (call,), None)
    channel = FrozenChannel.freeze((1, 2), (tool,), previous)
    first = channel.materialize()
    first[0].tool_calls[0]["args"]["value"].clear()
    first[1].response_metadata["refs"][0]["id"] = "changed"
    assert channel.materialize() == [call, tool]
    assert previous.materialize() == [call]
    assert call.tool_calls[0]["args"]["value"] == [2**80]
    assert tool.response_metadata["refs"][0]["id"] == "original"


def test_frozen_graph_copies_only_observed_messages_and_preserves_visible_boundaries(monkeypatch):
    from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
        FrozenChannel,
    )
    from app.services.infrastructure.rollout_context.checkpoint.codec import (
        message_channel,
    )

    original = AIMessage(id="previous", content="old", response_metadata={"nested": ["private"]})
    root = HumanMessage(id="root", content="new")
    channel = FrozenChannel.freeze((1,), (original,), None)
    copied = []
    copy = message_channel.deepcopy

    def observe(value):
        copied.append(value.id)
        return copy(value)

    monkeypatch.setattr(message_channel, "deepcopy", observe)
    first = channel.materialize((root,))
    assert first[-1] is root
    assert first.matching("root") == [root]
    output = AIMessage(id="answer", content="done")
    preview = first.preview([[output]])
    assert preview is not None and preview[-1] is output
    published = preview.publish()
    assert published[1:] == [root, output]
    assert len(first) == 2 and copied == []
    published[0].response_metadata["nested"].clear()
    assert next(iter(first)) is preview[0] is published[0]
    assert copied == ["previous"]
    assert channel.materialize()[0].response_metadata == {"nested": ["private"]}
    assert copied == ["previous", "previous"]
