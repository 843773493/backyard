from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from copy import deepcopy

import pytest

from app.api import message_stream as message_stream_api
from app.api.message_stream import _stream_message_events
from app.domain.message_stream.projection import apply_event, uncommitted_projection
from tests.unit.services.infrastructure.test_message_stream_store import (
    message_stream_store as message_stream_store,  # noqa: PLC0414 - 复用隔离的真实消息流
)

SESSION_ID = "ses_019bef80066f7038ae8e88ccb2e5e2ea"
THREAD_ID = "thr_019bef80066f7038ae8e88ccb2e5e2ea"


class _Request:
    """只实现 ``_stream_message_events`` 需要的断开探测。"""

    def __init__(self, disconnected: bool = False) -> None:
        self._disconnected = disconnected

    async def is_disconnected(self) -> bool:
        return self._disconnected


class _IdleRecords:
    """永不产出事件的记录流，用于观测空闲心跳。"""

    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self) -> _IdleRecords:
        return self

    async def __anext__(self) -> Mapping[str, object]:
        await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


def test_transcript_snapshot_only_omits_reasoning_with_exact_committed_anchor() -> None:
    blocks = [
        {"block_id": "committed", "block_index": 0, "model_call_id": "model", "status": "completed", "text": "committed reasoning"},
        {"block_id": "running", "block_index": 1, "model_call_id": "model", "status": "running", "text": "live reasoning"},
        {"block_id": "partial", "block_index": 2, "model_call_id": "model", "status": "completed", "partial": True, "text": "partial reasoning"},
    ]
    event = {"event_id": "anchor", "session_id": SESSION_ID, "thread_id": THREAD_ID,
             "turn_id": "turn", "turn_stream_id": "stream", "event_seq": 12, "type": "block.items_committed",
             "payload": {"view_id": "view", "view_revision": 3, "items": [
                 {"block_id": block["block_id"], "item_id": f"item-{index}", "block_index": index, "model_call_id": "model"}
                 for index, block in enumerate(blocks)
             ]}}
    wire = message_stream_api._public_event_json(event)
    assert wire["payload"] == event["payload"]
    for block in blocks:
        block["carrier_type"] = "reasoning"
        if block["status"] == "completed":
            block["completed_seq"] = 10
    state = apply_event({"blocks": blocks}, event)
    snapshot = dict(state, thread_id=THREAD_ID, stream_epoch="epoch", snapshot_seq=12, current_attempt=0,
                    resumable=True, stream_status="open", agent_loop_status="running")
    transcript = uncommitted_projection(snapshot)
    body = message_stream_api._public_snapshot(
        session_id=SESSION_ID, turn_id="turn", turn_stream_id="stream", snapshot=transcript,
    )
    assert len(body.blocks) == 1 and body.blocks[0].text == "live reasoning"
    assert body.blocks[0].history_anchor.item_id == "item-1"
    assert body.history_handoff.reasoning_count == 2
    assert body.history_handoff.snapshot_seq == 12
    assert blocks[0]["text"] == "committed reasoning"


@pytest.mark.parametrize("ui", [
    {"download": {"gateway_id": "gateway", "workspace_id": "workspace", "name": "a.txt",
                  "path": "backyard://gateway/workspace/workspace/resources/files/root/a.txt"}},
    {"terminal": {"resource_id": "term_123", "single_command": False}},
    {"program": {"states": {"failed": 1}, "categories": []}},
    {"program": {"states": {"succeeded": 1}, "categories": [{"category": "read", "count": 1, "first": 0}]}},
    {"mcp": {"gateway_id": "gateway", "workspace_id": "workspace", "server_id": "server",
             "registration_id": "registration", "persistent": False, "display_name": "工具库"}},
])
def test_transcript_snapshot_keeps_action_without_committed_result_body(ui: dict) -> None:
    call = {"tool_name": "workspace_file_transfer", "tool_call_id": "call"}
    execution = {**call, "tool_execution_id": "exec", "status": "completed", "result": "正文",
                 "tool_attempt_id": "exec", "completed_seq": 11, "ui": ui}
    snapshot = {
        "thread_id": THREAD_ID, "stream_epoch": "epoch", "snapshot_seq": 12, "current_attempt": 0,
        "resumable": True, "stream_status": "open", "agent_loop_status": "running",
        "tool_calls": [{**call, "result_anchor": {"item_id": "item", "view_id": "view", "view_revision": 3, "tool_attempt_id": "exec"}}],
        "tool_executions": [execution],
    }
    body = message_stream_api._public_snapshot(
        session_id=SESSION_ID, turn_id="turn", turn_stream_id="stream", snapshot=uncommitted_projection(snapshot),
    )
    assert body.tool_calls[0].result_anchor.item_id == "item"
    projected = body.tool_executions[0]
    assert projected.result is None
    assert projected.ui.model_dump(exclude_none=True) == ui
    assert execution["result"] == "正文"
    event = {"event_id": "complete", "session_id": SESSION_ID, "thread_id": THREAD_ID,
             "turn_id": "turn", "turn_stream_id": "stream", "event_seq": 11, "type": "tool.completed",
             "payload": {key: value for key, value in execution.items() if key != "completed_seq"}}
    assert message_stream_api._public_event_json(event)["payload"]["ui"] == ui


def test_public_snapshot_event_reuses_protobuf_json_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = {
        "event_id": "evt_snapshot",
        "session_id": SESSION_ID,
        "thread_id": "thr_019bef80066f7038ae8e88ccb2e5e2ea",
        "turn_id": "job_snapshot",
        "turn_stream_id": "str_snapshot",
        "event_seq": 7,
        "type": "stream.snapshot",
        "payload": {
            "stream_epoch": "epoch", "snapshot_seq": 7,
            "current_attempt": 0,
            "resumable": True,
            "stream_status": "open",
            "agent_loop_status": "running",
        },
    }
    serialized = {
        "type": "stream.snapshot",
        "payload": {"stream_epoch": "epoch", "stream_status": "open", "agent_loop_status": "running"},
    }
    json_projection_calls = 0

    monkeypatch.setattr(
        message_stream_api,
        "message_stream_to_proto",
        lambda _event: object(),
    )

    def serialize_event(_proto: object) -> dict[str, object]:
        nonlocal json_projection_calls
        json_projection_calls += 1
        return serialized

    monkeypatch.setattr(message_stream_api, "message_stream_to_json", serialize_event)

    result = message_stream_api._public_event_json(event)

    assert json_projection_calls == 1
    assert result == {
        "type": "stream.snapshot",
        "payload": {
            "stream_epoch": "epoch", "snapshot_seq": 7,
            "stream_status": "open",
            "agent_loop_status": "running",
            "current_attempt": 0,
            "resumable": True,
            "blocks": [],
            "tool_executions": [],
            "tool_calls": [],
            "model_calls": [],
            "activities": [],
            "resource_refs": [],
        },
    }


@pytest.mark.parametrize("sequence", [0, 2**53 + 1])
def test_http_and_ndjson_snapshot_projections_share_exact_integer_values(sequence: int) -> None:
    dynamic = {"started_seq": "9007199254740993", "snapshot_seq": "0"}
    event = {
        "event_id": "evt_snapshot", "session_id": SESSION_ID, "thread_id": THREAD_ID,
        "turn_id": "job_snapshot", "turn_stream_id": "str_snapshot", "event_seq": sequence,
        "type": "stream.snapshot", "payload": {
            "thread_id": THREAD_ID, "stream_epoch": "epoch", "snapshot_seq": sequence, "current_attempt": 0,
            "resumable": False, "stream_status": "completed", "agent_loop_status": "idle",
            "blocks": [{"block_id": "block_1", "started_seq": sequence, "last_event_seq": sequence,
                        "completed_seq": sequence, "items": [dynamic]}],
            "interrupt_request_id": "interrupt_1", "interrupt_status": "confirmed",
        },
    }
    original = deepcopy(event)
    snapshot = message_stream_api._public_snapshot(
        session_id=SESSION_ID, turn_id="job_snapshot", turn_stream_id="str_snapshot", snapshot=event["payload"],
    ).model_dump(mode="json", exclude_none=True)
    frame = message_stream_api._event_frame(event)
    assert json.loads(frame)["id"] == str(sequence)
    assert json.loads(frame)["event"] == "stream.snapshot"
    streamed = json.loads(frame)["data"]
    assert type(streamed["event_seq"]) is int and streamed["event_seq"] == sequence
    for field in ("session_id", "thread_id", "turn_id", "turn_stream_id"):
        assert streamed[field] == snapshot.pop(field)
    assert streamed["payload"] == snapshot
    assert snapshot["snapshot_seq"] == sequence and type(snapshot["snapshot_seq"]) is int
    assert snapshot["blocks"][0]["completed_seq"] == sequence
    assert type(snapshot["blocks"][0]["completed_seq"]) is int
    if sequence:
        assert snapshot["blocks"][0]["started_seq"] == sequence
        assert type(snapshot["blocks"][0]["started_seq"]) is int
    assert snapshot["blocks"][0]["items"] == [dynamic]
    assert snapshot["interrupt_state"] == {"request_id": "interrupt_1", "status": "confirmed"}
    assert event == original


@pytest.mark.asyncio
async def test_transcript_oversized_snapshot_references_http_body_before_next_delta() -> None:
    text = "甲" * 200_000
    event = {
        "event_id": "evt_snapshot", "session_id": SESSION_ID, "thread_id": THREAD_ID,
        "turn_id": "job_snapshot", "turn_stream_id": "str_snapshot", "event_seq": 17, "job_id": "job_snapshot",
        "type": "stream.snapshot",
        "payload": {
            "thread_id": THREAD_ID, "stream_epoch": "epoch", "snapshot_seq": 17, "current_attempt": 0,
            "resumable": True, "stream_status": "open", "agent_loop_status": "running",
            "blocks": [{"block_id": f"block_{index}", "text": text} for index in range(40)],
        },
    }

    async def records() -> AsyncIterator[dict]:
        yield event
        yield {**event, "event_id": "evt_delta", "type": "block.delta", "event_seq": 18,
               "payload": {"block_id": "block_39", "operation": "append", "text": "尾"}}

    reference, delta = [
        json.loads(frame) async for frame in _stream_message_events(records(), request=_Request(), bounded_transcript=True)
    ]
    assert reference == {"type": "event", "event": "transcript.snapshot_reference", "id": "17", "data": {
        "stream_epoch": "epoch",
        "turn_id": "job_snapshot", "turn_stream_id": "str_snapshot", "event_seq": 17, "job_id": "job_snapshot",
    }}
    assert delta["event"] == "block.delta" and delta["id"] == "18"
    assert delta["data"]["payload"]["text"] == "尾"
    snapshot = message_stream_api._public_snapshot(
        session_id=SESSION_ID, turn_id="job_snapshot", turn_stream_id="str_snapshot", snapshot=event["payload"],
    )
    assert snapshot.snapshot_seq == 17 and snapshot.blocks[-1].text == text


@pytest.mark.asyncio
async def test_message_stream_ndjson_emits_heartbeat_while_idle() -> None:
    """无事件时在心跳间隔后收到独立的 NDJSON 心跳帧。"""
    records = _IdleRecords()
    stream = _stream_message_events(
        records,
        request=_Request(),
        heartbeat_interval_seconds=0.01,
    )

    frame = await asyncio.wait_for(anext(stream), timeout=0.5)

    assert frame == '{"type":"heartbeat"}\n'
    await stream.aclose()
    assert records.closed is True


@pytest.mark.asyncio
async def test_message_stream_ndjson_emits_event_block_without_heartbeat() -> None:
    """有事件时输出完整事件帧，且不掺入心跳。"""
    identity = {
        "session_id": SESSION_ID,
        "thread_id": THREAD_ID,
        "turn_id": "job_ndjson_event",
        "turn_stream_id": "str_ndjson_event",
    }
    events = [
        {
            **identity,
            "event_id": "evt_ndjson_opened",
            "event_seq": 1,
            "type": "stream.opened",
            "payload": {"status": "open"},
        },
        {
            **identity,
            "event_id": "evt_ndjson_block_started",
            "event_seq": 2,
            "type": "block.started",
            "payload": {
                "block_id": "block_1",
                "block_index": 0,
                "carrier_type": "reasoning",
            },
        },
    ]

    async def event_records() -> AsyncIterator[Mapping[str, object]]:
        for event in events:
            yield event

    stream = _stream_message_events(
        event_records(), request=_Request(), heartbeat_interval_seconds=1
    )

    frames: list[str] = []
    for _ in range(2):
        frames.append(await asyncio.wait_for(anext(stream), timeout=0.5))

    assert json.loads(frames[0])["id"] == '1'
    assert json.loads(frames[0])["event"] == "stream.opened"
    assert json.loads(frames[1])["id"] == '2'
    assert json.loads(frames[1])["event"] == "block.started"
    assert all(frame.endswith("\n") for frame in frames)
    await stream.aclose()


@pytest.mark.asyncio
async def test_message_stream_ndjson_stops_heartbeat_after_disconnect() -> None:
    """客户端断开时不再发心跳并清理记录流。"""
    records = _IdleRecords()
    stream = _stream_message_events(
        records,
        request=_Request(disconnected=True),
        heartbeat_interval_seconds=0.01,
    )

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(stream), timeout=0.5)

    assert records.closed is True


@pytest.mark.asyncio
async def test_http_snapshot_shares_only_same_version_body_and_releases_after_last_reader(
    message_stream_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import BoundedSemaphore

    from fastapi import HTTPException

    from app.services.infrastructure import message_stream_store as streams

    store, resolver, session = message_stream_store
    thread = resolver.main_thread_id(session)
    writer = await store.open(session_id=session, thread_id=thread, turn_id="shared-body")
    body = ('🌍"\\\n\t\x00' * 38_000) + "尾"
    await writer.commit("block.delta", {"block_id": "plain", "text": "首块"})
    await writer.commit("block.delta", {"block_id": "live", "text": body})
    await writer.commit("block.delta", {"block_id": "second", "text": "正文" * 6_000})
    monkeypatch.setattr(streams, "_snapshot_slots", BoundedSemaphore(1))

    async def observe(scope, request_id, *, transcript=True):
        return await message_stream_api.get_message_stream_snapshot(
            session, writer.turn_id, scope, turn_stream_id=writer.turn_stream_id,
            execution_id=None, stream_epoch=store.stream_epoch(writer.turn_stream_id),
            transcript=transcript, request_id=request_id, thread_id=thread, store=store,
        )

    first, second, other = (streams.MessageStreamRead() for _ in range(3))
    with second.scope:
        with first.scope:
            left, right = await asyncio.gather(observe(first, "left"), observe(second, "right"))
            delivery, = store._snapshot_deliveries.values()
            # 大正文只借用投影文本块，交付端没有另外拼接或编码完整长串。
            assert sum(len(part) for part in delivery.body if isinstance(part, bytes)) < 4096
            assert max(len(part) for part in delivery.body if isinstance(part, str)) <= 4096
            left_parts = [chunk async for chunk in left.body_iterator]
            assert max(map(len, left_parts)) <= 64 * 1024
            assert json.loads(b"".join(left_parts))["request_id"] == "left"
            read = streams.MessageStreamRead()
            with read.scope, pytest.raises(HTTPException) as full:
                await observe(read, "exact", transcript=False)
            assert full.value.status_code == 503
        await writer.commit("block.delta", {"block_id": "live", "text": "新"})
        with other.scope, pytest.raises(HTTPException) as full:
            await observe(other, "new")
        assert full.value.status_code == 503
        right_parts = [chunk async for chunk in right.body_iterator]
        assert left_parts[1].obj is right_parts[1].obj
        response = json.loads(b"".join(right_parts))
        assert response["request_id"] == "right"
        assert [block["text"] for block in response["data"]["blocks"]] == ["首块", body, "正文" * 6_000]
    assert not store._snapshot_deliveries
    latest = streams.MessageStreamRead()
    with latest.scope:
        fresh = await observe(latest, "new")
        data = json.loads(b"".join([chunk async for chunk in fresh.body_iterator]))["data"]
        assert data["blocks"][1]["text"] == body + "新"


@pytest.mark.asyncio
async def test_slow_snapshot_releases_displaced_text_without_blocking_current_stream(message_stream_store, monkeypatch):
    from types import SimpleNamespace

    from app.services.infrastructure import message_stream_store as streams
    from app.services.infrastructure.message_stream_store import (
        MessageStreamCapacityError,
        MessageStreamRead,
    )

    store, resolver, session = message_stream_store
    thread = resolver.main_thread_id(session)
    writer = await store.open(session_id=session, thread_id=thread, turn_id="slow-snapshot")

    async def append(text):
        await writer.commit("block.delta", {"block_id": "live", "text": text, "operation": "append"})

    async def read(scope):
        return await message_stream_api.get_message_stream_snapshot(
            session, writer.turn_id, scope, turn_stream_id=writer.turn_stream_id,
            execution_id=None, stream_epoch=store.stream_epoch(writer.turn_stream_id),
            transcript=True, request_id="reading", thread_id=thread, store=store,
        )

    await writer.commit("tool_call", {"tool_call_id": "earlier", "tool_name": "shell", "arguments": {"parts": ["earlier"]}})
    await append("🌍" * (256 * 1024))
    slow, current = MessageStreamRead(), MessageStreamRead()
    with slow.scope:
        reply = await read(slow)
        delivery, = store._snapshot_deliveries.values()
        await anext(reply.body_iterator)
        await anext(reply.body_iterator)
        # 已经在发送的切片不能归还给队列。无法接纳的任务也不能撤销仍然可用的快照。
        await writer.begin_delivery()
        try:
            pending = writer._display
            assert not await pending.submit(asyncio.Event().wait, streams.MESSAGE_STREAM_DELIVERY_BYTES)
            assert delivery.body is not None
        finally:
            await writer.finish_delivery()
        # 慢端还在读时，追加正文不能反复遍历未改变的整轮工具参数。
        arguments = delivery.state["tool_calls"][0]["arguments"]
        measure = streams.sys.getsizeof

        def measure_changed(value):
            assert value is not arguments
            return measure(value)

        with monkeypatch.context() as patch:
            patch.setattr(streams, "sys", SimpleNamespace(getsizeof=measure_changed))
            await append("小")
        await append("后" * 150_000 + "新尾部")
        assert delivery.body is None and delivery.state is None
        # 旧响应仍在网络等待，已发出的切片只能在读取作用域结束后归还。
        assert 0 < store._delivery_room(writer.turn_stream_id) < streams.MESSAGE_STREAM_DELIVERY_BYTES
        with pytest.raises(MessageStreamCapacityError, match="在途容量"):
            await anext(reply.body_iterator)
        with current.scope:
            updated = await read(current)
            data = json.loads(b"".join([part async for part in updated.body_iterator]))["data"]
            text = data["blocks"][0]["text"]
            assert "消息流展示已截断" in text and text.endswith("新尾部")
    assert not store._snapshot_deliveries
    assert store._delivery_room(writer.turn_stream_id) == streams.MESSAGE_STREAM_DELIVERY_BYTES


@pytest.mark.asyncio
async def test_oversized_first_delta_and_tool_header_do_not_pin_whole_snapshot(message_stream_store):
    from app.services.infrastructure.message_stream_store import MessageStreamRead

    store, resolver, session = message_stream_store
    thread = resolver.main_thread_id(session)
    writer = await store.open(session_id=session, thread_id=thread, turn_id="large-first")
    for key, size in (("first", 220_000), ("recent", 48_000)):
        await writer.commit("tool_call", {
            "tool_call_id": key, "tool_name": "shell", "arguments": {"body": "a" * size},
            "arguments_complete": True,
        })
    await writer.commit("block.delta", {"block_id": "live", "text": "🌍" * 300_000 + "尾"})
    read = MessageStreamRead()
    with read.scope:
        reply = await message_stream_api.get_message_stream_snapshot(
            session, writer.turn_id, read, turn_stream_id=writer.turn_stream_id,
            execution_id=None, stream_epoch=store.stream_epoch(writer.turn_stream_id),
            transcript=True, request_id="reading", thread_id=thread, store=store,
        )
        delivery, = store._snapshot_deliveries.values()
        assert max(len(part) for part in delivery.body if isinstance(part, str)) <= 4096
        chunks = [chunk async for chunk in reply.body_iterator]
        assert max(len(chunk.obj) for chunk in chunks if isinstance(chunk, memoryview)) <= 32 * 1024
        actual = json.loads(b"".join(chunks))["data"]
        first, recent = actual["tool_calls"]
        assert first["arguments_complete"] is False and "展示已截断" in first["arguments"]["raw"]
        assert recent["arguments"] == {"body": "a" * 48_000} and recent["arguments_complete"] is True
        original = (await writer.snapshot())["payload"]
        assert original["tool_calls"][0]["arguments"] == {"body": "a" * 220_000}
        assert actual["blocks"][0]["text"] == original["blocks"][0]["text"]


@pytest.mark.asyncio
async def test_revoked_snapshot_drops_text_while_encoder_and_second_reader_wait(message_stream_store):
    import sys
    import threading
    from contextlib import ExitStack

    from app.services.infrastructure.message_stream_store import (
        MessageStreamCapacityError,
    )

    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session), turn_id="encoding")
    stream = writer.turn_stream_id
    entered, resume = threading.Event(), threading.Event()

    def stalled(snapshot, positions):
        entered.set()
        assert resume.wait(10)
        return message_stream_api._encode_snapshot(snapshot, positions)

    async def read():
        with ExitStack() as scope, pytest.raises(MessageStreamCapacityError):
            await store.encode_snapshot(stream, transcript=True, read_scope=scope, encode=stalled)

    await writer.commit("block.delta", {"block_id": "live", "text": "🌍" * 300_000})
    displaced = store._states[stream]["blocks"][0]["text"].chunks[-1]
    readers = [asyncio.create_task(read()) for _ in range(2)]
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        delivery, = store._snapshot_deliveries.values()
        assert delivery.readers == 2
        await writer.commit("block.delta", {"block_id": "live", "text": "后" * 150_000})
        assert not store._snapshot_deliveries
        # 旧尾块已移出当前投影。除测试局部变量和 getrefcount 参数外不应再有持有者。
        remaining = sys.getrefcount(displaced)
    finally:
        resume.set()
        await asyncio.gather(*readers)
    assert remaining == 2
    assert not store._snapshot_flights


@pytest.mark.asyncio
async def test_http_snapshot_streams_tool_results_and_errors_from_the_original_projection(message_stream_store):
    from app.services.infrastructure.message_stream_store import MessageStreamRead

    store, resolver, session = message_stream_store
    thread = resolver.main_thread_id(session)
    writer = await store.open(session_id=session, thread_id=thread, turn_id="tool-text")
    await writer.commit("block.delta", {"block_id": "intro", "text": "开始读取"})
    for index in range(35):
        identity = {"tool_execution_id": f"run-{index}", "tool_call_id": f"call-{index}", "tool_name": "read_file"}
        await writer.commit("tool.started", identity)
        await writer.commit("tool.completed", {
            **identity, "status": "completed", "result": str(index) + '内容🌍"\n' * 2000,
            "error": "转义\\\t" * 800 if index % 2 else "",
        })
    stream = writer.turn_stream_id
    original = store._states[stream]
    before = store._cached_stream_size_bytes(original)
    read = MessageStreamRead()
    with read.scope:
        reply = await message_stream_api.get_message_stream_snapshot(
            session, writer.turn_id, read, turn_stream_id=stream, execution_id=None,
            stream_epoch=store.stream_epoch(stream), transcript=True, request_id="tools", thread_id=thread, store=store,
        )
        # 编码也不能给原投影的长字符串留下额外的 UTF-8 副本。
        assert store._cached_stream_size_bytes(original) <= before + 4096
        delivery, = store._snapshot_deliveries.values()
        assert sum(len(part) for part in delivery.body if isinstance(part, bytes)) < 16384
        chunks = [chunk async for chunk in reply.body_iterator]
        assert max(map(len, chunks)) <= 16384
        expected = message_stream_api._public_snapshot(
            session_id=session, turn_id=writer.turn_id, turn_stream_id=stream,
            snapshot={**uncommitted_projection(original), "stream_epoch": store.stream_epoch(stream)},
        )
        assert json.loads(b"".join(chunks))["data"] == expected.model_dump(mode="json", exclude_none=True)


@pytest.mark.asyncio
async def test_concurrent_snapshot_waiters_do_not_take_the_first_readers_send_budget(message_stream_store):
    from contextlib import ExitStack

    from app.services.infrastructure.message_stream_store import (
        MESSAGE_STREAM_READERS_PER_THREAD,
        MessageStreamCapacityError,
    )

    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session), turn_id="readers")
    await writer.commit("tool_call", {
        "tool_call_id": "call", "tool_name": "shell", "arguments": {"body": "a" * 48_000},
    })
    stream = writer.turn_stream_id
    with ExitStack() as scope:
        readers = await asyncio.gather(*(
            store.encode_snapshot(stream, transcript=True, read_scope=scope, encode=message_stream_api._encode_snapshot)
            for _ in range(MESSAGE_STREAM_READERS_PER_THREAD)
        ), return_exceptions=True)
        assert not isinstance(readers[0], BaseException) and next(readers[0])
        assert any(isinstance(reader, MessageStreamCapacityError) for reader in readers)
        assert store._delivery_room(stream) >= 0
    assert not store._snapshot_deliveries and not store._snapshot_flights
    # HTTP 作用域先结束时，尚未耗尽的响应迭代器也不能继续读取和持有已释放的正文。
    with pytest.raises(MessageStreamCapacityError):
        next(readers[0])


@pytest.mark.asyncio
async def test_exact_and_transcript_snapshot_share_encoding_budget_without_blocking_writes(message_stream_store, monkeypatch):
    import threading
    from contextlib import ExitStack

    from app.services.infrastructure import message_stream_store as streams

    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session), turn_id="encoder")
    stream = writer.turn_stream_id
    await writer.commit("block.delta", {"block_id": "live", "text": "首段"})
    entered, resume = threading.Event(), threading.Event()
    calls = []

    run = streams.run_sync_shielded

    async def observe(operation, *args, **kwargs):
        calls.append(operation)
        return await run(operation, *args, **kwargs)

    monkeypatch.setattr(streams, "run_sync_shielded", observe)

    def encode(snapshot, positions):
        entered.set()
        assert resume.wait(10)
        return message_stream_api._encode_snapshot(snapshot, positions)

    with ExitStack() as scope:
        async def read(transcript):
            return await store.encode_snapshot(stream, transcript=transcript, read_scope=scope, encode=encode)

        first = asyncio.create_task(read(True))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            second = asyncio.create_task(read(False))
            await asyncio.sleep(0)
            # 同 Turn 的两个编码不能并发，但编码时活动投影仍可接纳新事件。
            during = len(calls)
            available = store._delivery_room(stream)
            await writer.commit("block.delta", {"block_id": "live", "text": "新段"})
        finally:
            resume.set()
        left, right = await asyncio.gather(first, second)
        assert during == 1 and len(calls) == 2
        assert available <= streams.MESSAGE_STREAM_DELIVERY_BYTES // 2
        assert list(left) == list(right)
