"""真实事件提交复用未改写分支，同时保留旧快照、失败与公开读取的隔离。"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from threading import Event

import psutil
import pytest

from app.domain.message_stream.projection import (
    MESSAGE_STREAM_BLOCK_TEXT_MAX_CHARS,
    MESSAGE_STREAM_TEXT_TRUNCATION_MARKER,
    MESSAGE_STREAM_TOOL_TEXT_MAX_CHARS,
    apply_event,
)
from app.protocol.codecs.message_stream import message_stream_to_proto
from app.services.infrastructure.message_stream_store import (
    MESSAGE_STREAM_REPLAY_BYTES,
    MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS,
    MessageStreamError,
)
from app.services.infrastructure.rollout_context.execution.item_commits import (
    TranscriptCommit,
)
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
    first, second = snapshot["blocks"]
    assert snapshot["history_handoff"]["view_id"] == "view"
    assert "_had_committed_reply" not in snapshot
    assert first["text"] == second["text"] == text
    assert before["payload"]["blocks"] == []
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

@pytest.mark.parametrize("interrupt", ["lost", "terminal", "capacity"])
async def test_handoff_rechecks_only_pending_scope_without_another_frame(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch, interrupt: str,
) -> None:
    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session),
                              turn_id="handoff", execution_id="exec-handoff")
    stream = writer.turn_stream_id
    await writer.begin_delivery()
    rows = {}
    for index in range(2):
        key = f"b{index}"
        await writer.commit("block.delta", {"block_id": key, "text": key, "carrier_type": "reasoning"},
                            model_call_id="model")
        await writer.commit("block.completed", {"block_id": key})
        rows[key] = ("block.items_committed", {"block_id": key, "block_index": 0,
                                              "model_call_id": "model", "item_id": f"item-{key}"})
    received = Event()
    release = Event()
    checks = []

    def resolve(candidates, *, transcript=None, pending=None):
        if pending is not None:
            assert pending["models"] == ["model"] and pending["execution_id"] == "exec-handoff"
            checks.append(pending)
            candidates = {key: rows[key] for _, key, _, _ in pending["blocks"]}
            received.set()
            assert release.wait(5)
        return {"block.items_committed": {"view_id": "view", "view_revision": 2,
                                         "items": [item for _, item in candidates.values()]}}

    async def lost(*args, **kwargs):
        return None

    if interrupt == "terminal":
        await writer.finish_delivery()
        await writer.commit("stream.completed", {})
    elif interrupt == "capacity":
        monkeypatch.setattr(writer._display.budget, "max_bytes", 0)
    else:
        monkeypatch.setattr(writer, "emit", lost)
    before = await store.get_state(stream)
    epoch = store.stream_epoch(stream)
    writer.handoff({"b0": rows["b0"]}, TranscriptCommit(), resolve)
    try:
        assert await asyncio.to_thread(received.wait, 4)
        if interrupt == "lost":
            await writer.commit("block.delta", {"block_id": "b2", "text": "新增", "carrier_type": "reasoning"},
                                model_call_id="model")
            await writer.commit("block.completed", {"block_id": "b2"})
            rows["b2"] = ("block.items_committed", {**rows["b0"][1], "block_id": "b2", "item_id": "item-b2"})
            writer.handoff({"b2": rows["b2"]}, TranscriptCommit(), resolve)
    finally:
        release.set()
        if writer._handoff_task:
            await asyncio.wait_for(writer._handoff_task, 5)
        await writer.finish_delivery()
    after = await store.get_state(stream)
    assert not after["blocks"] and after["history_handoff"]["reasoning_count"] == len(rows)
    assert len(checks) == (2 if interrupt == "lost" else 1)
    assert not writer._handoffs and not writer._display.budget.used
    if interrupt == "terminal":
        assert after["snapshot_seq"] == before["snapshot_seq"] and epoch != store.stream_epoch(stream)
    else:
        assert after["snapshot_seq"] > before["snapshot_seq"]



@pytest.mark.asyncio
async def test_continuous_tool_handoff_retains_only_unsettled_scope(message_stream_store: MessageStreamStoreCase) -> None:
    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session),
                              turn_id="pressure", execution_id="pressure")
    stream = writer.turn_stream_id
    process = psutil.Process()
    samples = []
    peak = process.memory_info().rss
    for count in range(1, 5001):
        model, call, attempt = f"m{count}", f"c{count}", f"t{count}"
        await writer.commit("model.started", {"model_call_id": model, "attempt": count})
        view = {"view_id": f"v{count}", "view_revision": count}
        if count % 5 == 0:
            await writer.commit("block.delta", {"block_id": model, "carrier_type": "reasoning", "text": "思考"}, model_call_id=model)
            await writer.commit("block.completed", {"block_id": model})
            await writer.commit("block.items_committed", {**view, "items": [
                {"model_call_id": model, "block_id": model, "block_index": 0, "item_id": f"b{count}"},
            ]})
        await writer.commit("tool_call", {"tool_call_id": call, "tool_name": "read_file",
                            "arguments": {"path": "README.md"}, "arguments_complete": True}, model_call_id=model)
        await writer.commit("tool_call.completed", {"tool_call_id": call, "arguments_complete": True})
        await writer.commit("model.completed", {"model_call_id": model, "status": "completed"})
        tool = {"tool_call_id": call, "tool_name": "read_file", "tool_execution_id": attempt}
        await writer.commit("tool.started", tool)
        await writer.commit("tool.completed", {**tool, "status": "completed", "result": "正文" * 1024, "outcome": "success"})
        before = store._cached_stream_size_bytes(store._states[stream])
        await writer.commit("tool.items_committed", {**view, "items": [
            {"tool_call_id": call, "item_id": f"args{count}", "is_result": False},
            {"tool_call_id": call, "item_id": f"result{count}", "is_result": True, "tool_attempt_id": attempt},
        ]})
        if count % 10 == 0:
            peak = max(peak, process.memory_info().rss)
        if count not in {10, 100, 1000, 3000, 5000}:
            continue
        state = store._states[stream]
        assert state["history_handoff"]["tool_count"] == count
        assert state["history_handoff"]["reasoning_count"] == count // 5
        assert state["history_handoff"]["item_count"] == 2 * count + count // 5
        assert not any(state[key] for key in ("tool_calls", "tool_executions", "activities", "blocks"))
        assert [m["model_call_id"] for m in state["model_calls"]] == ["m1", model]
        replay = store._replay_events[stream]
        assert len(replay) == len(store._event_ids[stream]) == len(store._replay_sizes[stream]) <= MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS
        assert sum(store._replay_sizes[stream].values()) <= MESSAGE_STREAM_REPLAY_BYTES
        size = store._cached_stream_size_bytes(state)
        event = await writer.snapshot()
        samples.append({"count": count, "entities": len(state["model_calls"]), "held": size, "released": before - size,
                        "cached": store._cached_stream_size_bytes(state, store._event_ids[stream]),
                        "replay_count": len(replay), "replay_bytes": sum(store._replay_sizes[stream].values()),
                        "wire": message_stream_to_proto(event).ByteSize(),
                        "json": len(json.dumps(event, ensure_ascii=False).encode()), "peak_rss_sampled": peak})
        print("continuous", samples[-1])
    assert max(row["held"] for row in samples) < 16_384
    assert max(row["wire"] for row in samples) < 2048
    assert all(row["released"] > 4096 for row in samples)


@pytest.mark.parametrize("count", [10, 100, 1000, 3000, 5000])
async def test_batch_tool_handoff_reclaims_imported_attempts(message_stream_store: MessageStreamStoreCase, count: int) -> None:
    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session), turn_id="batch")
    event = await writer.snapshot()
    state = event["payload"]
    items = []
    for index in range(count):
        call, attempt = f"c{index}", f"t{index}"
        state["tool_calls"].append({"tool_call_id": call, "completed_seq": 1, "arguments": {"path": str(index)}})
        state["tool_executions"].append({"tool_execution_id": attempt, "tool_call_id": call, "completed_seq": 2,
                                         "result": str(index) + "正文" * 1024})
        items.extend([{"tool_call_id": call, "item_id": f"a{index}", "is_result": False},
                      {"tool_call_id": call, "item_id": f"r{index}", "is_result": True, "tool_attempt_id": attempt}])
    before = store._cached_stream_size_bytes(state)
    peak = psutil.Process().memory_info().rss
    next_state = apply_event(state, {"type": "tool.items_committed", "event_seq": 3, "payload": {
        "view_id": "batch", "view_revision": 1, "items": items,
    }})
    assert not next_state["tool_calls"] and not next_state["tool_executions"]
    assert next_state["history_handoff"]["tool_count"] == count
    size = store._cached_stream_size_bytes(next_state)
    assert size < 8192
    print("batch", {"count": count, "held": size, "released": before - size,
                    "wire": message_stream_to_proto({**event, "payload": next_state}).ByteSize(),
                    "peak_rss_sampled": max(peak, psutil.Process().memory_info().rss)})
