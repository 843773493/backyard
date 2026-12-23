from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from copy import deepcopy

import pytest

from app.api import message_stream as message_stream_api
from app.api.message_stream import _stream_message_events
from app.domain.message_stream.projection import apply_event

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
    state = apply_event({"blocks": blocks}, event)
    snapshot = dict(state, thread_id=THREAD_ID, snapshot_seq=12, current_attempt=0,
                    resumable=True, stream_status="open", agent_loop_status="running")
    transcript = message_stream_api._transcript_snapshot_payload(snapshot)
    body = message_stream_api._public_snapshot(
        session_id=SESSION_ID, turn_id="turn", turn_stream_id="stream", snapshot=transcript,
    )
    assert body.blocks[0].text is None
    assert body.blocks[0].history_anchor.item_id == "item-0"
    assert body.blocks[1].text == "live reasoning"
    assert body.blocks[2].text == "partial reasoning"
    assert state["blocks"][0]["text"] == "committed reasoning"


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
            "snapshot_seq": 7,
            "current_attempt": 0,
            "resumable": True,
            "stream_status": "open",
            "agent_loop_status": "running",
        },
    }
    serialized = {
        "type": "stream.snapshot",
        "payload": {"stream_status": "open", "agent_loop_status": "running"},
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
            "snapshot_seq": 7,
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
def test_http_and_sse_snapshot_projections_share_exact_integer_values(sequence: int) -> None:
    dynamic = {"started_seq": "9007199254740993", "snapshot_seq": "0"}
    event = {
        "event_id": "evt_snapshot", "session_id": SESSION_ID, "thread_id": THREAD_ID,
        "turn_id": "job_snapshot", "turn_stream_id": "str_snapshot", "event_seq": sequence,
        "type": "stream.snapshot", "payload": {
            "thread_id": THREAD_ID, "snapshot_seq": sequence, "current_attempt": 0,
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
            "thread_id": THREAD_ID, "snapshot_seq": 17, "current_attempt": 0,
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
        "turn_id": "job_snapshot", "turn_stream_id": "str_snapshot", "event_seq": 17, "job_id": "job_snapshot",
    }}
    assert delta["event"] == "block.delta" and delta["id"] == "18"
    assert delta["data"]["payload"]["text"] == "尾"
    snapshot = message_stream_api._public_snapshot(
        session_id=SESSION_ID, turn_id="job_snapshot", turn_stream_id="str_snapshot", snapshot=event["payload"],
    )
    assert snapshot.snapshot_seq == 17 and snapshot.blocks[-1].text == text


@pytest.mark.asyncio
async def test_message_stream_sse_emits_heartbeat_while_idle() -> None:
    """无事件时在心跳间隔后收到 SSE 注释心跳。"""
    records = _IdleRecords()
    stream = _stream_message_events(
        records,
        request=_Request(),
        heartbeat_interval_seconds=0.01,
    )

    frame = await asyncio.wait_for(anext(stream), timeout=0.5)

    assert frame == '{"type":"heartbeat"}\n'
    # 心跳必须是 SSE 注释，不得伪装成业务事件（否则前端会收到未知 type）。
    assert "event:" not in frame
    assert "data:" not in frame
    await stream.aclose()
    assert records.closed is True


@pytest.mark.asyncio
async def test_message_stream_sse_emits_event_block_without_heartbeat() -> None:
    """有事件时输出完整事件帧，且不掺入心跳。"""
    identity = {
        "session_id": SESSION_ID,
        "thread_id": THREAD_ID,
        "turn_id": "job_sse_event",
        "turn_stream_id": "str_sse_event",
    }
    events = [
        {
            **identity,
            "event_id": "evt_sse_opened",
            "event_seq": 1,
            "type": "stream.opened",
            "payload": {"status": "open"},
        },
        {
            **identity,
            "event_id": "evt_sse_block_started",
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
    assert all(": heartbeat" not in frame for frame in frames)
    await stream.aclose()


@pytest.mark.asyncio
async def test_message_stream_sse_stops_heartbeat_after_disconnect() -> None:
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
