"""NDJSON 控制帧与 HTTP 快照必须共用同一条公共投影。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import get_job_service, get_message_stream_store, get_session_service
from app.api.message_stream import _event_frame
from app.api.message_stream import router as message_stream_router
from app.core.path_utils import get_session_path_resolver
from app.core.session_lifecycle_gate import SessionLifecycleGate
from app.core.trace_middleware import TraceMiddleware
from app.protocol.codecs.message_stream import (
    message_stream_to_json,
    message_stream_to_proto,
)
from app.services.infrastructure import message_stream_store as store_module
from app.services.infrastructure.message_stream_store import MessageStreamStore
from tests.support.catalog_session_bundle import seed_catalog_session_bundle

_IDENTITY_FIELDS = ("session_id", "thread_id", "turn_id", "turn_stream_id")


@pytest.fixture
def message_stream_api() -> tuple[FastAPI, MessageStreamStore, str, str]:
    output_root = (
        Path.cwd() / "out/tests/contracts/api/test_message_stream_snapshot_projection"
    )
    workspace_root = output_root / "workspace"
    if workspace_root.exists():
        shutil.rmtree(workspace_root)
    sessions_root = workspace_root / ".boxteam" / "sessions"
    resolver = get_session_path_resolver(sessions_root)
    resolver.initialize()
    session_id = "ses_019bef80066f7038ae8e88ccb2e5e2ea"
    turn_id = "job_snapshot_projection"
    seed_catalog_session_bundle(sessions_root, session_id)

    store = MessageStreamStore(path_resolver=resolver)
    gate = SessionLifecycleGate(sessions_root)
    api = FastAPI()
    api.add_middleware(TraceMiddleware)
    api.include_router(message_stream_router, prefix="/api/v1")
    api.dependency_overrides[get_message_stream_store] = lambda: store
    api.dependency_overrides[get_job_service] = lambda: SimpleNamespace(
        thread_control_snapshot=AsyncMock(return_value=SimpleNamespace(job_id=None)),
    )
    api.dependency_overrides[get_session_service] = lambda: SimpleNamespace(
        resolve_main_thread=AsyncMock(side_effect=resolver.main_thread_id),
        session_read_admission=gate.shared,
    )
    try:
        yield api, store, session_id, turn_id
    finally:
        api.dependency_overrides.clear()


def _headers(request_id: str) -> dict[str, str]:
    return {"X-Local-Token": "local-dev-token", "X-Request-ID": request_id}


def _frames(body: str) -> list[dict[str, object]]:
    return [frame["data"] for frame in map(json.loads, body.splitlines()) if frame["type"] == "event"]


@pytest.mark.asyncio
async def test_snapshot_control_frame_matches_http_snapshot_payload(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, store, session_id, turn_id = message_stream_api
    # 两次真实 store 模型生命周期，块归属不能被当前模型身份覆盖。
    monkeypatch.setattr(store_module, "MESSAGE_STREAM_MAX_BYTES", 1_000)
    monkeypatch.setattr(store_module, "MESSAGE_STREAM_RETAINED_BYTES", 260)
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    for attempt in range(1, 3):
        model_call_id = f"model_{attempt}"
        block_id = f"block_{attempt}"
        await writer.commit(
            "model.started", {"model_call_id": model_call_id, "attempt": attempt, "model": "primary"},
            model_call_id=model_call_id,
        )
        await writer.commit(
            "block.started", {"block_id": block_id, "carrier_type": "text", "block_index": 0},
            model_call_id=model_call_id, block_id=block_id,
        )
        for index in range(6):
            await writer.commit(
                "block.delta",
                {"block_id": block_id, "carrier_type": "text", "operation": "append", "text": f"增量-{index}"},
                model_call_id=model_call_id, block_id=block_id,
            )
        await writer.commit(
            "block.completed", {"block_id": block_id, "carrier_type": "text", "status": "completed"},
            model_call_id=model_call_id, block_id=block_id,
        )
        await writer.commit(
            "model.completed", {"model_call_id": model_call_id, "attempt": attempt, "outcome": "accepted"},
            model_call_id=model_call_id,
        )
    # 终态快照让订阅在推送控制帧后自然结束，同时覆盖 resumable=False。
    await writer.commit("stream.failed", {"code": "execution_lost", "message": "后端重启", "resumable": False, "after_interrupt_requested": False})

    # 新 store 只读原持久快照及日志，不由测试补写恢复所需的块身份。
    cold_store = MessageStreamStore(path_resolver=store._path_resolver)
    api.dependency_overrides[get_message_stream_store] = lambda: cold_store

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        # 游标早于保留范围，订阅必须改推 stream.snapshot 控制帧。
        stream_response = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream",
            headers=_headers("req_snapshot_control"),
        )
        snapshot_response = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream/snapshot",
            headers=_headers("req_snapshot_http"),
        )

    assert stream_response.status_code == 200
    assert snapshot_response.status_code == 200
    frames = _frames(stream_response.text)
    control = next(frame for frame in frames if frame["type"] == "stream.snapshot")
    assert control["type"] == "stream.snapshot"
    sse_payload = control["payload"]
    assert isinstance(sse_payload, dict)
    http_payload = snapshot_response.json()["data"]
    http_core = {
        key: value for key, value in http_payload.items() if key not in _IDENTITY_FIELDS
    }

    # 两条出口共用同一份公共投影：去掉 HTTP 信封替代字段后逐键一致。
    assert http_core == sse_payload
    assert control["event_seq"] == sse_payload["snapshot_seq"]
    # 定位字段只保留在事件信封中，控制帧 payload 不得重复承载。
    assert all(field not in sse_payload for field in _IDENTITY_FIELDS)
    # 零值与空 repeated 必须在控制帧里显式存在。
    assert sse_payload["current_attempt"] == 2
    assert sse_payload["resumable"] is False
    for field in (
        "blocks",
        "tool_calls",
        "tool_executions",
        "model_calls",
        "activities",
        "resource_refs",
    ):
        assert isinstance(sse_payload[field], list)
    assert [block.get("items") for block in sse_payload["blocks"]] == [[], []]
    assert [(block["block_id"], block["model_call_id"]) for block in sse_payload["blocks"]] == [
        ("block_1", "model_1"), ("block_2", "model_2"),
    ]
    assert sse_payload["current_model_call_id"] == "model_2"


@pytest.mark.asyncio
async def test_non_snapshot_event_wire_format_is_unchanged(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
) -> None:
    _, store, session_id, turn_id = message_stream_api
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    cases = [
        (
            "model.started",
            {"model_call_id": "mc_1", "attempt": 1, "model": "primary"},
            {"model_call_id": "mc_1"},
        ),
        (
            "block.started",
            {"block_id": "b1", "block_index": 0, "carrier_type": "text"},
            {"block_id": "b1"},
        ),
        (
            "block.delta",
            {
                "block_id": "b1",
                "carrier_type": "text",
                "operation": "append",
                "text": "x",
            },
            {"block_id": "b1"},
        ),
        (
            "block.completed",
            {
                "block_id": "b1",
                "block_index": 0,
                "carrier_type": "text",
                "status": "completed",
                "completion_reason": "upstream_completed",
            },
            {"block_id": "b1"},
        ),
        (
            "tool.started",
            {"tool_execution_id": "e1", "tool_call_id": "c1", "tool_name": "shell"},
            {"tool_execution_id": "e1"},
        ),
        (
            "tool.completed",
            {
                "tool_execution_id": "e1",
                "tool_call_id": "c1",
                "tool_name": "shell",
                "status": "completed",
                "outcome": "success",
            },
            {"tool_execution_id": "e1"},
        ),
        ("stream.completed", {"status": "completed"}, {}),
        (
            "stream.interrupted",
            {"interrupt_request_id": "i1", "status": "interrupted"},
            {},
        ),
        (
            "stream.failed",
            {
                "code": "execution_lost",
                "message": "后端重启",
                "after_interrupt_requested": False,
                "resumable": False,
            },
            {},
        ),
        (
            "interrupt.requested",
            {"interrupt_request_id": "i1", "reason": "user_requested"},
            {},
        ),
    ]

    for index, (event_type, payload, envelope) in enumerate(cases, start=1):
        event = {
            "event_id": f"evt_{index}",
            "session_id": session_id,
            "thread_id": store._path_resolver.main_thread_id(session_id),
            "turn_id": turn_id,
            "turn_stream_id": writer.turn_stream_id,
            "event_seq": index,
            "type": event_type,
            "payload": payload,
            **envelope,
        }
        expected = message_stream_to_json(message_stream_to_proto(event))
        frame = json.loads(_event_frame(event))
        assert frame["type"] == "event"
        assert frame["event"] == event_type
        assert frame["id"] == str(index)
        actual = frame["data"]

        assert actual == expected, event_type
        # 非快照事件不得被公共投影补出快照专属的空数组或零值标量。
        assert actual["payload"] == expected["payload"], event_type
