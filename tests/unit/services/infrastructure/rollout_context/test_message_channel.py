"""消息 Delta 控制输入与官方 reducer 的身份、顺序合同。"""

import sys
import tracemalloc
from copy import deepcopy
from time import perf_counter_ns

import pytest
from langchain_core.messages import AIMessage, RemoveMessage, ToolMessage
from langgraph.channels import DeltaChannel
from langgraph.errors import InvalidUpdateError
from langgraph.graph.message import (
    REMOVE_ALL_MESSAGES,
    _messages_delta_reducer,
    add_messages,
)
from langgraph.pregel._algo import PregelTaskWrites, local_read
from langgraph.types import Overwrite

from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessagesDeltaChannel,
    MessageWindow,
    message_snapshot,
    replay_message_values,
)


@pytest.mark.parametrize("writes", [
    [[RemoveMessage(id="a"), AIMessage(id="a", content="同批替换")]],
    [[RemoveMessage(id="a"), RemoveMessage(id="a")]],
    [[RemoveMessage(id="a")], [AIMessage(id="a", content="后批新增")]],
    [[RemoveMessage(id=REMOVE_ALL_MESSAGES), AIMessage(id="c", content="清空后新增")]],
])
def test_control_batches_preserve_official_message_identity_and_order(writes):
    initial = [AIMessage(id="a", content="旧 a"), AIMessage(id="b", content="旧 b")]
    expected = initial
    for batch in writes:
        expected = add_messages(expected, batch)
    actual = replay_message_values(initial, writes)
    assert [message.model_dump() for message in actual] == [message.model_dump() for message in expected]


def test_cold_replay_rejects_message_without_persisted_id():
    channel = MessagesDeltaChannel().from_checkpoint([])
    with pytest.raises(ValueError, match="稳定 ID"):
        channel.replay_writes([("task", "messages", [AIMessage(content="损坏的写入")])])


def _fresh(channel, batch):
    task = PregelTaskWrites((), "model", [("messages", batch)], ())
    return local_read(None, {"messages": channel}, {}, task, ["messages"], fresh=True)["messages"]


def test_reused_node_output_cannot_change_committed_or_preview_message_ids():
    channel = MessagesDeltaChannel().from_checkpoint([])
    output = ToolMessage(content="第一次", tool_call_id="tool")
    pending = _fresh(channel, [output])
    initial_id = output.id
    assert initial_id and pending[-1].id == initial_id
    channel.update([[output]])
    output.id = "second"
    output.content = "第二次"
    channel.update([[output]])
    assert [m.id for m in pending] == [initial_id]
    assert [(m.id, m.content) for m in channel.get()] == [(initial_id, "第一次"), ("second", "第二次")]


def test_preview_and_snapshots_keep_their_original_members_across_replacement():
    channel = MessagesDeltaChannel().from_checkpoint([])
    channel.update([[AIMessage(id="a", content="前驱"), AIMessage(id="b", content="尾部")]])
    original = message_snapshot(channel.get())
    branch = _fresh(channel, [AIMessage(id="c", content="未采用")])
    assert [m.id for m in channel.get()] == ["a", "b"]
    channel.update([[AIMessage(id="c", content="已采用")]])
    assert [m.content for m in branch[::-1]] == ["未采用", "尾部", "前驱"]
    restored = MessagesDeltaChannel().from_checkpoint(original)
    restored.update([[AIMessage(id="d", content="独立分支")]])
    assert [m.id for m in restored.get()] == ["a", "b", "d"]
    assert type(deepcopy(original).value) is list
    assert [m.id for m in original.value] == ["a", "b"]
    channel.update([[AIMessage(id="a", content="替换"), AIMessage(id="a", content="再次替换")]])
    channel.update([[AIMessage(id="d", content="新增")]])
    assert [m.content for m in channel.get()] == ["再次替换", "尾部", "已采用", "新增"]
    channel.update([[RemoveMessage(id="a")], [AIMessage(id="a", content="重新添加")]])
    assert [m.id for m in channel.get()] == ["b", "c", "d", "a"]
    channel.update([[RemoveMessage(id=REMOVE_ALL_MESSAGES), AIMessage(id="d", content="清空")]])
    assert [m.content for m in channel.get()] == ["清空"]
    channel.update([Overwrite([AIMessage(id="a", content="覆盖")])])
    channel.update([[AIMessage(id="d", content="新分支")]])
    assert [m.content for m in channel.get()] == ["覆盖", "新分支"]
    with pytest.raises(InvalidUpdateError):
        channel.update([Overwrite([]), Overwrite([])])


@pytest.mark.parametrize(("count", "width"), [(10, 10000), (1000, 100), (10000, 10), (1000, 1000)])
def test_warm_reducer_and_fresh_read_skip_closed_history(monkeypatch, count, width):
    channel = MessagesDeltaChannel().from_checkpoint([])
    history = [AIMessage(id=f"old-{i}", content="x" * width) for i in range(count)]
    channel.update([history])
    original = channel.get()
    call = AIMessage(id="call", content="", tool_calls=[{"name": "read", "id": "tool", "args": {}}])
    result = ToolMessage(id="result", content="读取", tool_call_id="tool")
    old_ids = set(map(id, history)) | set(map(id, original))
    reads = comparisons = 0
    attribute = AIMessage.__getattribute__
    equal = AIMessage.__eq__

    def observe(message, key):
        nonlocal reads
        if key == "id" and id(message) in old_ids:
            reads += 1
        return attribute(message, key)

    def compare(message, other):
        nonlocal comparisons
        if id(message) in old_ids:
            comparisons += 1
        return equal(message, other)

    def reject_scan(_window):
        pytest.fail("普通追加不应遍历历史消息")

    with monkeypatch.context() as patch:
        patch.setattr(AIMessage, "__getattribute__", observe)
        patch.setattr(AIMessage, "__eq__", compare)
        patch.setattr(MessageWindow, "__iter__", reject_scan)
        baseline = DeltaChannel(_messages_delta_reducer).from_checkpoint(history)
        for current in (baseline, channel):
            reads = comparisons = 0
            preview_ns = update_ns = 0
            snapshots = [current.get()]
            # 每个保留的中间状态都覆盖全部旧消息。用首项引用增量核对完整新列表份数。
            first = current.get()[0]
            references = sys.getrefcount(first)
            tracemalloc.start()
            try:
                for value in (call, result):
                    start = perf_counter_ns()
                    pending = _fresh(current, [value])
                    preview_ns += perf_counter_ns() - start
                    assert pending[-1].id == value.id
                    assert len(pending) == len(current.get()) + 1
                    start = perf_counter_ns()
                    current.update([[value]])
                    update_ns += perf_counter_ns() - start
                    snapshots.extend([pending, current.get()])
                    assert current.get()[-1].id == pending[-1].id
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            copies = sys.getrefcount(first) - references
            del pending
            print(f"{type(current).__name__} rows={count} width={width} old_ids={reads} eq={comparisons} "
                  f"retained_old_refs={copies * count} preview_ns={preview_ns} update_ns={update_ns} peak_bytes={peak}")
            if current is channel:
                assert reads == comparisons == copies == 0
            else:
                assert reads >= count and copies == 4
    assert list(original) == history
    assert list(channel.get()) == [*history, call, result]
