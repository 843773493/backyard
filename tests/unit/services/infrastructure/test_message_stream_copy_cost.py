"""真实事件提交复用未改写分支，同时保留旧快照、失败与公开读取的隔离。"""

from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest

from app.domain.message_stream.projection import (
    MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS,
    MESSAGE_STREAM_TEXT_TRUNCATION_MARKER,
    MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS,
)
from app.services.infrastructure.message_stream_store import MessageStreamError
from tests.unit.services.infrastructure.test_message_stream_store import (
    MessageStreamStoreCase,
)
from tests.unit.services.infrastructure.test_message_stream_store import (
    message_stream_store as message_stream_store,  # noqa: PLC0414 - 复用按当前测试文件隔离的 fixture
)


@pytest.mark.asyncio
async def test_small_deltas_bound_display_and_keep_full_arguments_independent(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session), turn_id="many-parts")
    delta = {"block_id": "live", "operation": "append", "text": "甲💡乙"}
    for index in range(100_000):
        await writer.commit("block.delta", delta)
        if index == 49_999:
            middle = await store.get_state(writer.turn_stream_id)
    assert middle["blocks"][0]["text"] == delta["text"] * 50_000
    call = {"tool_call_id": "partial", "tool_name": "read_file"}
    raw = "头" * 100_000 + "尾" * 100_000
    await writer.commit("tool_call.delta", {**call, "arguments_delta": raw})
    await writer.commit("tool_call.delta", {**call, "arguments_delta": "终"})
    await writer.commit("tool_call.completed", {**call, "arguments_complete": True})
    snapshot = (await writer.snapshot())["payload"]
    marker = MESSAGE_STREAM_TEXT_TRUNCATION_MARKER
    for text, full, limit in (
        (snapshot["blocks"][0]["text"], delta["text"] * 100_000, MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS),
        (snapshot["tool_calls"][0]["arguments"]["raw"], raw + "终", MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS),
    ):
        head, tail = text.split(marker)
        assert len(text) == limit and head and tail
        assert full.startswith(head) and full.endswith(tail)
    assert snapshot["tool_calls"][0]["arguments_complete"] is False
    assert len(store._replay_events[writer.turn_stream_id]) == 2
    assert store._cached_stream_size_bytes(store._states[writer.turn_stream_id], {}) < 2 * 1024 * 1024


@pytest.mark.asyncio
async def test_delta_reuses_untouched_branches_and_preserves_published_snapshots(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(
        session_id=session_id, thread_id=resolver.main_thread_id(session_id), turn_id="copy-cost",
    )
    await writer.commit("tool_call", {
        "tool_call_id": "known-call", "arguments": {"parts": ["original"]},
    })
    for block_id in ("first", "second"):
        await writer.commit("block.delta", {
            "block_id": block_id, "operation": "item_upsert",
            "item": {"id": "item", "nested": {"parts": [block_id]}},
        })
    before = store._states[writer.turn_stream_id]
    original = deepcopy(before)
    subscription = await store.subscribe(writer.turn_stream_id)
    try:
        committed = await writer.commit("block.delta", {
            "block_id": "first", "operation": "item_patch",
            "item": {"id": "item", "new_field": "changed"},
        })
        event = await asyncio.wait_for(subscription.get(), timeout=1)
        after = store._states[writer.turn_stream_id]
        assert event == committed
        assert before == original
        # 高频 delta 的分配只随目标块增长，不递归复制其余模型、工具和正文。
        assert after["tool_calls"] is before["tool_calls"]
        assert after["blocks"][1] is before["blocks"][1]
        assert after["blocks"][0] is not before["blocks"][0]
        assert after["blocks"][0]["items"] is not before["blocks"][0]["items"]
        assert after["blocks"][0]["items"][0]["nested"] is before["blocks"][0]["items"][0]["nested"]
        assert after["blocks"][0]["items"][0]["new_field"] == "changed"
        frozen = deepcopy(after)
        await writer.commit("block.delta", {
            "block_id": "second", "operation": "append", "text": "next",
        })
        appended = store._states[writer.turn_stream_id]
        assert appended["blocks"][1]["items"] is after["blocks"][1]["items"]
        assert after == frozen
        await writer.commit("tool_call.delta", {
            "tool_call_id": "known-call", "arguments": {"parts": ["updated"], "pair": ("left", "right")},
        })
        assert before == original
        assert after == frozen
        snapshot = await writer.snapshot()
        snapshot["payload"]["tool_calls"][0]["arguments"]["parts"].append("caller")
        current = await store.get_state(writer.turn_stream_id)
        assert current["tool_calls"][0]["arguments"]["parts"] == ["updated"]
        events = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
        original_event = deepcopy(events[-1])
        assert original_event["payload"]["arguments"]["pair"] == ["left", "right"]
        events[-1]["payload"]["arguments"]["parts"].append("caller")
        page = await store.list_events(
            session_id=session_id, turn_stream_id=writer.turn_stream_id,
            after_seq=original_event["event_seq"] - 1, limit=1,
        )
        assert page == [original_event]
        cached_event = await writer.get_event(original_event["event_id"])
        assert cached_event is not None and cached_event["payload"]["arguments"]["parts"] == ["updated"]
    finally:
        await store.unsubscribe(subscription)


@pytest.mark.asyncio
async def test_rejected_delta_keeps_cached_and_durable_state_unchanged(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(
        session_id=session_id, thread_id=resolver.main_thread_id(session_id), turn_id="copy-failure",
    )
    await writer.commit("block.delta", {
        "block_id": "first", "operation": "append", "text": "original",
    })
    before = store._states[writer.turn_stream_id]
    original = deepcopy(before)
    events = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
    with pytest.raises(MessageStreamError, match="结构化 block.delta 缺少 item"):
        await writer.commit("block.delta", {
            "block_id": "first", "operation": "item_patch", "item": None,
        })
    assert store._states[writer.turn_stream_id] is before
    assert before == original
    assert await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id) == events


@pytest.mark.asyncio
async def test_turn_pressure_releases_anchored_content_before_shortening_live_tail(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session = message_stream_store
    thread = resolver.main_thread_id(session)
    writer = await store.open(session_id=session, thread_id=thread, turn_id="pressure")
    text = "🌍" * 210_000
    await writer.commit("block.delta", {"block_id": "old", "text": text}, model_call_id="m")
    await writer.commit("block.completed", {"block_id": "old"})
    await writer.commit("block.items_committed", {
        "view_id": "view", "view_revision": 1,
        "items": [{"block_id": "old", "block_index": 0, "model_call_id": "m", "item_id": "old-item"}],
    })
    before = await writer.snapshot()
    for index in range(2):
        await writer.commit("block.delta", {"block_id": str(index), "text": text})
    snapshot = (await writer.snapshot())["payload"]
    old, first, second = snapshot["blocks"]
    assert old["history_anchor"]["item_id"] == "old-item"
    assert "text" not in old and "_had_reply" not in old
    assert first["text"] == second["text"] == text
    assert before["payload"]["blocks"][0]["text"] == text
    arguments = {"path": text}
    event = await writer.commit("tool_call", {
        "tool_call_id": "huge", "arguments": arguments, "arguments_complete": True,
    })
    assert event["payload"]["arguments"] == arguments
    await writer.commit("tool_call.completed", {"tool_call_id": "huge", "arguments_complete": True})
    call = (await writer.snapshot())["payload"]["tool_calls"][0]
    assert call["arguments_complete"] is False
    assert MESSAGE_STREAM_TEXT_TRUNCATION_MARKER in call["arguments"]["raw"]
    for index in range(3, 103):
        await writer.commit("block.delta", {"block_id": str(index), "text": text + str(index)})
        await writer.commit("block.completed", {"block_id": str(index)})
        assert store._cached_stream_size_bytes(store._states[writer.turn_stream_id], {}) <= 2 * 1024 * 1024
    blocks = (await writer.snapshot())["payload"]["blocks"]
    assert blocks[-1]["text"].endswith("🌍102")
    assert MESSAGE_STREAM_TEXT_TRUNCATION_MARKER in blocks[1]["text"]
    await writer.commit("stream.completed", {})
    assert (session, thread) in store._thread_replies


@pytest.mark.asyncio
@pytest.mark.parametrize("middle, tail", [("", ""), ("正文", ""), ("", "正文")])
async def test_omission_marker_preserves_real_reply_presence(
    message_stream_store: MessageStreamStoreCase, middle: str, tail: str,
) -> None:
    store, resolver, session = message_stream_store
    thread = resolver.main_thread_id(session)
    writer = await store.open(session_id=session, thread_id=thread, turn_id="reply-presence")
    padding = " " * 150_000
    await writer.commit("block.delta", {"block_id": "reply", "text": padding + middle + padding})
    await writer.commit("block.delta", {"block_id": "reply", "text": tail})
    await writer.commit("stream.completed", {})
    block = (await writer.snapshot())["payload"]["blocks"][0]
    assert "_had_reply" not in block and MESSAGE_STREAM_TEXT_TRUNCATION_MARKER in block["text"]
    assert ((session, thread) in store._thread_replies) is bool(middle or tail)
