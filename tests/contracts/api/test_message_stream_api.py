from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import get_job_service, get_message_stream_store, get_session_service
from app.api.message_stream import router as message_stream_router
from app.core.path_utils import get_session_path_resolver
from app.core.session_lifecycle_gate import SessionLifecycleGate
from app.core.trace_middleware import TraceMiddleware
from app.services.infrastructure.message_stream_store import MessageStreamStore
from tests.support.catalog_session_bundle import seed_catalog_session_bundle


@pytest.fixture
def message_stream_api() -> tuple[FastAPI, MessageStreamStore, str, str]:
    output_root = Path.cwd() / "out/tests/contracts/api/test_message_stream_api"
    workspace_root = output_root / "workspace"
    if workspace_root.exists():
        shutil.rmtree(workspace_root)
    sessions_root = workspace_root / ".bkyd" / "sessions"
    resolver = get_session_path_resolver(sessions_root)
    resolver.initialize()
    # API 路径参数强制 canonical session_id（OpenSpec 2.1）。
    session_id = "ses_019bef80066f7038ae8e88ccb2e5e2ea"
    turn_id = "job_message_stream_api"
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


def _headers(request_id: str = "req_message_stream_api") -> dict[str, str]:
    return {
        "X-Local-Token": "local-dev-token",
        "X-Request-ID": request_id,
    }


def _ndjson_events(body: str) -> list[dict[str, object]]:
    return [frame["data"] for frame in map(json.loads, body.splitlines()) if frame["type"] == "event"]


@pytest.mark.asyncio
async def test_message_stream_requires_auth_before_resolving_session_thread() -> None:
    """会话级与显式 thread 请求均先认证，不读取 SessionService。"""
    session_id = "ses_00000000400070008000000000000099"
    thread_id = "thr_00000000700070008000000000000001"
    session_service_calls = 0
    session_service = SimpleNamespace(
        resolve_main_thread=AsyncMock(),
        resolve_thread=AsyncMock(),
    )

    def provide_session_service() -> SimpleNamespace:
        nonlocal session_service_calls
        session_service_calls += 1
        return session_service

    api = FastAPI()
    api.add_middleware(TraceMiddleware)
    api.include_router(message_stream_router, prefix="/api/v1")
    api.dependency_overrides[get_session_service] = provide_session_service
    paths = (
        f"/api/v1/sessions/{session_id}/threads/{thread_id}/transcript/events",
        f"/api/v1/sessions/{session_id}/turns/turn_missing/message-stream",
        f"/api/v1/sessions/{session_id}/turns/turn_missing/message-stream?thread_id={thread_id}",
        f"/api/v1/sessions/{session_id}/turns/turn_missing/message-stream/snapshot",
        f"/api/v1/sessions/{session_id}/turns/turn_missing/message-stream/snapshot?thread_id={thread_id}",
        f"/api/v1/sessions/{session_id}/turns/turn_missing/message-stream/events",
        f"/api/v1/sessions/{session_id}/turns/turn_missing/message-stream/events?thread_id={thread_id}",
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        responses = [await client.get(path) for path in paths]

    assert [response.status_code for response in responses] == [401] * len(paths)
    assert session_service_calls == 0
    session_service.resolve_main_thread.assert_not_called()
    session_service.resolve_thread.assert_not_called()


@pytest.mark.asyncio
async def test_message_stream_ndjson_replay_and_terminal_close(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
) -> None:
    api, store, session_id, turn_id = message_stream_api
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    await writer.commit(
        "block.started",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "reasoning",
        },
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_1",
            "operation": "append",
            "text": "已持久化",
        },
    )
    await writer.commit(
        "block.completed",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "reasoning",
            "status": "completed",
            "completion_reason": "upstream_completed",
        },
    )
    await writer.commit("stream.completed", {"status": "completed"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream",
            headers=_headers("req_sse_replay"),
        )

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req_sse_replay"
    assert response.headers["x-message-stream-id"] == writer.turn_stream_id
    assert response.headers["x-accel-buffering"] == "no"
    events = _ndjson_events(response.text)
    assert [event["event_seq"] for event in events] == [1, 2, 3, 4, 5]
    assert events[-1]["type"] == "stream.completed"


@pytest.mark.asyncio
async def test_message_stream_snapshot_replaces_state_and_preserves_request_id(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
) -> None:
    api, store, session_id, turn_id = message_stream_api
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    await writer.commit(
        "model.started",
        {"model_call_id": "model_1", "attempt": 1, "model": "primary"},
        model_call_id="model_1",
    )
    await writer.commit(
        "block.started",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "text",
        },
        model_call_id="model_1",
        block_id="block_1",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "text",
            "operation": "append",
            "text": "当前答案",
        },
        model_call_id="model_1",
        block_id="block_1",
    )
    await writer.commit(
        "tool_call",
        {
            "tool_call_id": "call_1",
            "tool_name": "shell",
            "arguments": {"command": "pwd"},
            "status": "streaming",
        },
    )
    await writer.commit(
        "tool.started",
        {
            "tool_execution_id": "exec_1",
            "tool_call_id": "call_1",
            "tool_name": "shell",
        },
        tool_execution_id="exec_1",
    )
    await writer.commit(
        "model.failed",
        {
            "model_call_id": "model_1",
            "attempt": 1,
            "outcome": "upstream_error",
            "error_code": "provider_error",
            "message": "上游失败详情",
        },
        model_call_id="model_1",
    )
    await writer.commit("stream.failed", {"code": "execution_lost", "message": "后端重启", "resumable": False, "after_interrupt_requested": False})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream/snapshot",
            headers=_headers("req_snapshot"),
        )

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req_snapshot"
    body = response.json()
    assert body["request_id"] == "req_snapshot"
    snapshot = body["data"]
    assert snapshot["turn_stream_id"] == writer.turn_stream_id
    assert snapshot["stream_status"] == "failed"
    assert snapshot["failure"]["code"] == "execution_lost"
    assert snapshot["blocks"][0]["text"] == "当前答案"
    assert snapshot["blocks"][0]["model_call_id"] == "model_1"
    assert snapshot["model_calls"][0]["outcome"] == "upstream_error"
    assert "error_code" not in snapshot["model_calls"][0]
    assert "message" not in snapshot["model_calls"][0]
    assert snapshot["tool_calls"][0]["arguments"] == {"command": "pwd"}
    assert snapshot["tool_executions"][0]["status"] == "completed"
    assert snapshot["tool_executions"][0]["outcome"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_failed_legacy_snapshot_drops_internal_tool_call_error_without_500(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
) -> None:
    api, store, session_id, turn_id = message_stream_api
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    await writer.commit(
        "tool_call",
        {
            "tool_call_id": "call_legacy",
            "tool_name": "read_file",
            "arguments": {"path": "legacy.txt"},
            "status": "incomplete",
            "completion_reason": "agent_event_timeout",
            "error": "内部错误详情不属于公共 ToolCall schema",
        },
    )
    await writer.commit("stream.failed", {"code": "agent_event_timeout", "message": "Agent 事件流等待模型响应超过 60 秒", "resumable": False, "after_interrupt_requested": False})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream/snapshot",
            headers=_headers("req_legacy_snapshot"),
        )

    assert response.status_code == 200
    snapshot = response.json()["data"]
    assert snapshot["stream_status"] == "failed"
    assert snapshot["failure"]["code"] == "agent_event_timeout"
    assert snapshot["tool_calls"][0]["tool_call_id"] == "call_legacy"
    assert "error" not in snapshot["tool_calls"][0]


@pytest.mark.asyncio
async def test_active_snapshot_projects_model_failure_without_500(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
) -> None:
    api, store, session_id, turn_id = message_stream_api
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    await writer.commit(
        "model.failed",
        {
            "model_call_id": "model_active_failure",
            "attempt": 9,
            "outcome": "upstream_error",
            "error_code": "ScopeCancelledError",
            "message": "运行时 scope 已取消: reason=scope_deadline_exceeded",
            "retryable": True,
        },
        model_call_id="model_active_failure",
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream/snapshot",
            headers=_headers("req_active_model_failure"),
        )

    assert response.status_code == 200
    snapshot = response.json()["data"]
    assert snapshot["stream_status"] == "open"
    assert snapshot["failure"]["code"] == "ScopeCancelledError"
    assert snapshot["failure"]["message"].startswith("运行时 scope 已取消")
    assert "model_call_id" not in snapshot["failure"]
    assert snapshot["model_calls"][0]["outcome"] == "upstream_error"


@pytest.mark.asyncio
async def test_message_stream_replay_after_cursor_and_unknown_stream_error(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
) -> None:
    api, store, session_id, turn_id = message_stream_api
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_api", "reason": "user_requested"},
    )
    await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_api", "status": "interrupted"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        base = f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream"
        snapshot = (await client.get(base + "/snapshot", headers=_headers("req_epoch"))).json()["data"]
        epoch = snapshot["stream_epoch"]
        for params in ({"after_seq": 1}, {"stream_epoch": "old", "after_seq": 999}):
            gone = await client.get(base + "/events", params=params, headers=_headers("req_gone"))
            assert gone.status_code == 410 and gone.json()["detail"]["code"] == "message_stream_epoch_gone"
            reset = await client.get(base, params=params, headers=_headers("req_rebuild"))
            assert reset.headers["X-Message-Stream-Epoch"] == epoch
            frame = reset.json()
            assert frame["event"] == "stream.snapshot" and frame["data"]["payload"]["stream_epoch"] == epoch
        stale = await client.get(base + "/snapshot", params={"stream_epoch": "old"}, headers=_headers("req_stale"))
        assert stale.status_code == 410 and stale.json()["detail"]["code"] == "message_stream_epoch_gone"
        replay = await client.get(
            base + "/events",
            params={"after_seq": 1, "stream_epoch": epoch},
            headers=_headers("req_replay"),
        )
        unknown = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream",
            params={"turn_stream_id": "strm_does_not_exist"},
            headers=_headers("req_unknown"),
        )
        missing_snapshot = await client.get(
            f"/api/v1/sessions/{session_id}/turns/job_without_stream/message-stream/snapshot",
            headers=_headers("req_missing_snapshot"),
        )

    assert replay.status_code == 200
    assert replay.headers["X-Message-Stream-Epoch"] == epoch
    replay_body = replay.json()
    assert replay_body["request_id"] == "req_replay"
    assert [event["event_seq"] for event in replay_body["data"]] == [2, 3]
    assert replay_body["data"][-1]["type"] == "stream.interrupted"
    assert unknown.status_code == 404
    assert missing_snapshot.status_code == 404


@pytest.mark.asyncio
async def test_message_stream_cursor_beyond_high_water_is_rejected_not_hung(
    message_stream_api: tuple[FastAPI, MessageStreamStore, str, str],
) -> None:
    """越界游标必须在两条续播入口上都 fail-closed，且不能把连接永久挂住。

    回归：``after_seq`` 越过服务端最高事件序号时，``list_events`` 静默返回空页，
    SSE 生成器既无重放事件、流又非终态，于是永久阻塞在订阅队列上——HTTP 连接
    既不返回也不结束。这里冻结修复后的契约：SSE 与 events 两条入口都返回 400，
    并带 ``message_stream_cursor_ahead`` 诊断码。
    """
    api, store, session_id, turn_id = message_stream_api
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id=turn_id)
    await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "text"},
        block_id="block_1",
    )
    high_water_seq = int((await store.get_state(writer.turn_stream_id))["snapshot_seq"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api),
        base_url="http://testserver",
    ) as client:
        # 修复前该请求会挂死：加超时把「永久挂起」显式落成测试失败而不是卡住整套。
        sse = await asyncio.wait_for(
            client.get(
                f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream",
                params={"after_seq": high_water_seq + 1, "stream_epoch": store.stream_epoch(writer.turn_stream_id)},
                headers=_headers("req_ahead_sse"),
            ),
            timeout=5.0,
        )
        replay = await client.get(
            f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream/events",
            params={"after_seq": high_water_seq + 1, "stream_epoch": store.stream_epoch(writer.turn_stream_id)},
            headers=_headers("req_ahead_events"),
        )

    assert sse.status_code == 400
    assert sse.headers["x-request-id"] == "req_ahead_sse"
    assert sse.json()["detail"]["code"] == "message_stream_cursor_ahead"
    assert sse.json()["detail"]["high_water_seq"] == high_water_seq
    assert replay.status_code == 400
    assert replay.json()["detail"]["code"] == "message_stream_cursor_ahead"
    # 恰好追平的游标仍是合法空页。
    assert (
        await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
            after_seq=high_water_seq,
        )
        == []
    )
