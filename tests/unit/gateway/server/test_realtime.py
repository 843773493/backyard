"""统一 WS 真实经过 ASGI owner、鉴权和 Trace；不启动后台服务。"""
from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.testclient import TestClient

from app.core.trace_middleware import TraceMiddleware
from app.gateway.proxy_upstream import ProxyStreamingResponse
from app.gateway.server import realtime as api
from app.protocol.event_stream import encode_event
from app.protocol.realtime import (
    REALTIME_MAX_ERROR_BYTES,
    REALTIME_MAX_LINE_BYTES,
)


@pytest.fixture
def realtime_client(monkeypatch):
    monkeypatch.setattr(api, "verify_gateway_token", lambda token: token if token == "test-token" else _unauthorized())
    app = FastAPI()
    app.state.realtime_subscriptions = LifetimeScope("test-realtime")
    app.add_middleware(TraceMiddleware)
    app.include_router(api.router)
    calls, closed = [], []
    cleanup_started, cleanup_release = threading.Event(), threading.Event()
    app.state.realtime_cleanup = (cleanup_started, cleanup_release)

    @app.get('/api/v1/session-catalog/events/stream')
    async def events(request: Request, after: int = 0, x_backyard_workspace_id: str | None = Header(default=None)):
        calls.append((after, x_backyard_workspace_id, request.state.request_id))
        if after == 98:
            async with request.scope["suspend_handshake"]():
                await asyncio.sleep(0)
        if after == 410:
            raise HTTPException(410, detail={"code": "cursor_gone"})
        if after == 413:
            raise HTTPException(413, detail="x" * REALTIME_MAX_ERROR_BYTES)

        async def generate():
            try:
                if after == 500:
                    raise RuntimeError("owner-failed credential test-token")
                if after == 502:
                    raise httpx.RemoteProtocolError("owner-failed credential test-token")
                if after == 504:
                    raise httpx.ReadTimeout("owner-failed credential test-token")
                if after == 23:
                    raw = encode_event("changed", {"text": "中文\n下一行"}, id=23).encode()
                    boundary = raw.index("中".encode()) + 1
                    yield raw[:boundary]
                    yield raw[boundary:] + b'{"type":"heartbeat"}\n'
                elif after == 24:
                    yield b'{"type":"event"'
                    return
                elif after == 25:
                    yield b'{"type":"event","event":"changed","id":25,"data":{}}\n'
                    return
                elif after == 26:
                    # 任一分片都不足以触发单行上限，累计输入必须在解码前被拒绝。
                    yield b" " * (REALTIME_MAX_LINE_BYTES // 2)
                    yield b" " * (REALTIME_MAX_LINE_BYTES // 2)
                elif after in (998, 999):
                    for seq in range(after - 997):
                        yield encode_event("changed", {"text": "大" * api._WINDOW_BYTES}, id=seq).encode()
                else:
                    yield encode_event("changed", {}, id=after + 1).encode()
                await asyncio.Event().wait()
            finally:
                if after == 777:
                    cleanup_started.set()
                    async def finish():
                        await asyncio.to_thread(cleanup_release.wait)
                        closed.append(after)
                    await run_cleanup_shielded(finish)
                else:
                    closed.append(after)
        return ProxyStreamingResponse(generate(), media_type='application/x-ndjson')

    with TestClient(app) as client:
        try:
            yield client, calls, closed
        finally:
            client.portal.call(app.state.realtime_subscriptions.close)


def _unauthorized():
    raise HTTPException(401, 'invalid token')


def authenticate(client):
    socket = client.websocket_connect('/api/gateway/realtime')
    return socket


def subscribe(socket, identity, after=0, workspace='one'):
    socket.send_json({"type": "subscribe", "subscription_id": identity,
                      "path": f'/api/v1/session-catalog/events/stream?after={after}',
                      "headers": {"X-Backyard-Workspace-ID": workspace}})


def test_multiple_workspaces_and_cancel_keep_other_subscription(realtime_client):
    client, calls, closed = realtime_client
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        ready = socket.receive_json()
        assert ready['type'] == 'ready' and ready['request_id']
        subscribe(socket, 1, 7)
        header = socket.receive_json()
        assert header['type'] == 'headers' and header['status'] == 200
        assert header['headers']['x-request-id'] == calls[0][2] != ready['request_id']
        assert socket.receive_json() == {"type": "event", "subscription_id": 1, "event": "changed", "id": "8", "data": {}}
        subscribe(socket, 2, 12, 'two')
        assert socket.receive_json()['subscription_id'] == 2
        assert socket.receive_json()['subscription_id'] == 2
        socket.send_json({'type': 'unsubscribe', 'subscription_id': 1})
        subscribe(socket, 3, 20)
        assert socket.receive_json()['subscription_id'] == 3
        socket.receive_json()
        assert 12 not in closed
        assert [(call[0], call[1]) for call in calls] == [(7, 'one'), (12, 'two'), (20, 'one')]
    assert set(closed) == {7, 12, 20}


def test_gateway_shutdown_releases_subscriptions_without_waiting_for_browser_disconnect(realtime_client):
    client, calls, closed = realtime_client
    with authenticate(client) as first, authenticate(client) as second:
        for socket, after in [(first, 7), (second, 12)]:
            socket.send_json({"type": "auth", "token": "test-token"})
            assert socket.receive_json()["type"] == "ready"
            subscribe(socket, 1, after)
            assert socket.receive_json()["type"] == "headers"
            assert socket.receive_json()["type"] == "event"

        client.portal.call(client.app.state.realtime_subscriptions.close)
        assert set(closed) == {7, 12}
        subscribe(first, 2, 20)
        assert first.receive() == {"type": "websocket.close", "code": 1012, "reason": "gateway_shutdown"}
        assert [call[0] for call in calls] == [7, 12]


@pytest.mark.parametrize("frame", ["ready", "headers", "error"])
async def test_disconnected_transport_settles_realtime_handler(realtime_client, frame):
    client, _, closed = realtime_client
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    incoming.put_nowait({
        "type": "websocket.receive", "text": json.dumps({
            "type": "auth", "token": "invalid" if frame == "error" else "test-token",
        }),
    })
    if frame == "headers":
        incoming.put_nowait({
            "type": "websocket.receive", "text": json.dumps({
                "type": "subscribe", "subscription_id": 1,
                "path": "/api/v1/session-catalog/events/stream?after=7",
            }),
        })

    sent: list[str] = []

    async def send(message):
        kind = message["type"]
        if kind == "websocket.send":
            kind = json.loads(message["text"])["type"]
        sent.append(kind)
        if kind == frame:
            # 复现 Uvicorn 的读端已见断开、写端正在发送的竞态。
            raise RuntimeError(
                "Unexpected ASGI message 'websocket.send', after sending 'websocket.close' "
                "or response already completed."
            )

    await asyncio.wait_for(client.app({
        "type": "websocket", "scheme": "ws", "path": "/api/gateway/realtime",
        "query_string": b"", "headers": [], "state": {},
    }, incoming.get, send), 3)
    expected = ["ready", "headers"] if frame == "headers" else [frame]
    assert sent == ["websocket.accept", *expected]
    assert closed == []


def test_http_failure_preserves_status_and_other_subscription(realtime_client):
    client, _, _ = realtime_client
    with authenticate(client) as socket:
        socket.send_json({'type': 'auth', 'token': 'test-token'})
        socket.receive_json()
        subscribe(socket, 1, 410)
        response = socket.receive_json()
        assert response['status'] == 410 and response['headers']['x-request-id']
        assert 'cursor_gone' in response['error_body']
        assert socket.receive_json() == {'type': 'end', 'subscription_id': 1}
        subscribe(socket, 2, 2)
        assert socket.receive_json()['status'] == 200
        socket.receive_json()


@pytest.mark.parametrize(("after", "reason"), [
    (26, "JSON 行超出字节预算"),
    (413, "错误正文超出字节预算"),
])
def test_oversized_workspace_response_releases_only_originating_subscription(realtime_client, after, reason):
    client, calls, _ = realtime_client
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        socket.receive_json()
        subscribe(socket, 1, after)
        if after == 26:
            assert socket.receive_json()["status"] == 200
        failed = socket.receive_json()
        assert (failed["type"], failed["status"], failed["subscription_id"]) == ("error", 422, 1)
        assert failed["request_id"] == calls[0][2] and reason in failed["message"]
        subscribe(socket, 2, 8)
        assert socket.receive_json()["status"] == 200
        assert socket.receive_json()["id"] == "9"


@pytest.mark.parametrize(("status", "error_type"), [
    (500, "RuntimeError"), (502, "RemoteProtocolError"), (504, "ReadTimeout"),
])
def test_stream_failure_preserves_safe_reason_and_exact_request_without_closing_sibling(
    realtime_client, caplog, status, error_type,
):
    client, calls, closed = realtime_client
    with authenticate(client) as socket:
        socket.send_json({'type': 'auth', 'token': 'test-token'})
        connection_id = socket.receive_json()['request_id']
        subscribe(socket, 1, 7, 'healthy')
        socket.receive_json()
        socket.receive_json()
        subscribe(socket, 2, status, 'failed')
        headers = socket.receive_json()
        error = socket.receive_json()
        assert headers['type'] == 'headers' and headers['status'] == 200
        assert error['type'] == 'error' and error['subscription_id'] == 2
        assert error['status'] == status
        assert error['path'] == f'/api/v1/session-catalog/events/stream?after={status}'
        assert error['request_id'] == headers['headers']['x-request-id'] == calls[1][2]
        assert error['request_id'] != connection_id
        assert 'owner-failed' in error['message']
        assert error['detail']['details']['error_type'] == error_type
        assert error['detail']['details']['stage'] == 'realtime-subscription'
        assert 'test-token' not in json.dumps(error) and 'test-token' not in caplog.text
        assert 7 not in closed
        subscribe(socket, 3, 8, 'later')
        assert socket.receive_json()['subscription_id'] == 3
        assert socket.receive_json()['subscription_id'] == 3
    assert set(closed) == {7, status, 8}


def test_slow_large_subscription_does_not_block_control_or_other_stream(realtime_client):
    client, _, closed = realtime_client
    with authenticate(client) as socket:
        socket.send_json({'type': 'auth', 'token': 'test-token'})
        socket.receive_json()
        subscribe(socket, 1, 999)
        assert socket.receive_json()['status'] == 200
        large = socket.receive_text()
        sent = len(large.encode("utf-8"))
        assert sent > api._WINDOW_BYTES
        assert json.loads(large)["id"] == "0"
        # 不确认大流；它必须独立反压，另一流仍能返回。
        subscribe(socket, 2, 3)
        assert socket.receive_json()['subscription_id'] == 2
        assert socket.receive_json()['subscription_id'] == 2
        socket.send_json({'type': 'ack', 'subscription_id': 1, 'consumed_bytes': sent})
        assert socket.receive_json()['subscription_id'] == 1
        socket.send_json({'type': 'unsubscribe', 'subscription_id': 1})
        # 后续订阅仍可建立；连接关闭时必须等全部取消任务结清。
        subscribe(socket, 3, 4)
        # 取消前已发送的数据仍可能在途；只能跳过受字节窗口约束的原订阅数据。
        assert socket.receive_json()['subscription_id'] == 3
        assert socket.receive_json()['subscription_id'] == 3
    assert set(closed) == {999, 3, 4}


def test_connection_budget_is_reused_after_ack_and_unsubscribe(realtime_client, monkeypatch):
    client, _, _ = realtime_client
    monkeypatch.setattr(api, "REALTIME_MAX_CONNECTION_BYTES", 8 * api._WINDOW_BYTES)
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        socket.receive_json()
        subscribe(socket, 1, 998)
        assert socket.receive_json()["status"] == 200
        sent = len(socket.receive_text().encode("utf-8"))
        assert sent > api._WINDOW_BYTES
        subscribe(socket, 2, 998)
        assert socket.receive_json()["status"] == 200
        rejected = socket.receive_json()
        assert (rejected["subscription_id"], rejected["status"]) == (2, 503)
        subscribe(socket, 3, 3)
        assert socket.receive_json()["subscription_id"] == 3
        assert socket.receive_json()["id"] == "4"

        socket.send_json({"type": "ack", "subscription_id": 1, "consumed_bytes": sent})
        subscribe(socket, 4, 998)
        assert socket.receive_json()["status"] == 200
        assert json.loads(socket.receive_text())["subscription_id"] == 4
        socket.send_json({"type": "unsubscribe", "subscription_id": 4})
        subscribe(socket, 5, 5)
        assert socket.receive_json()["subscription_id"] == 5
        assert socket.receive_json()["id"] == "6"
        subscribe(socket, 6, 998)
        assert socket.receive_json()["status"] == 200
        assert json.loads(socket.receive_text())["subscription_id"] == 6


def test_connection_admission_precedes_opening_upstream(realtime_client, monkeypatch):
    client, calls, _ = realtime_client
    monkeypatch.setattr(api, "REALTIME_MAX_SUBSCRIPTIONS", 2)
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        socket.receive_json()
        for identity in (1, 2):
            subscribe(socket, identity, identity)
            assert socket.receive_json()["status"] == 200
            assert socket.receive_json()["subscription_id"] == identity
        subscribe(socket, 3, 3)
        rejected = socket.receive_json()
        assert (rejected["subscription_id"], rejected["status"]) == (3, 429)
        assert rejected["message"] == "实时连接的逻辑订阅已达上限（2）"
        assert [call[0] for call in calls] == [1, 2]


def test_slow_unsubscribe_cleanup_keeps_other_control_frames_live(realtime_client):
    client, _, closed = realtime_client
    started, release = client.app.state.realtime_cleanup
    # 旧实现会等到保险释放才处理下一帧；新实现须在释放之前返回兄弟订阅。
    safeguard = threading.Timer(2, release.set)
    try:
        with authenticate(client) as socket:
            socket.send_json({'type': 'auth', 'token': 'test-token'})
            socket.receive_json()
            subscribe(socket, 1, 777)
            assert socket.receive_json()['subscription_id'] == 1
            socket.receive_json()
            safeguard.start()
            socket.send_json({'type': 'unsubscribe', 'subscription_id': 1})
            subscribe(socket, 2, 8)
            assert socket.receive_json()['subscription_id'] == 2
            assert socket.receive_json()['subscription_id'] == 2
            assert started.wait(1) and not release.is_set()
            assert 777 not in closed
            release.set()
        assert set(closed) == {777, 8}
    finally:
        release.set()
        safeguard.cancel()


def test_rejects_invalid_auth_and_unregistered_write(realtime_client):
    client, calls, _ = realtime_client
    with authenticate(client) as socket:
        socket.send_json({'type': 'auth', 'token': 'wrong'})
        assert socket.receive_json()['status'] == 401
    with authenticate(client) as socket:
        socket.send_json({'type': 'auth', 'token': 'test-token'})
        socket.receive_json()
        socket.send_json({'type': 'subscribe', 'subscription_id': 1, 'path': '/api/v1/sessions', 'method': 'POST'})
        error = socket.receive_json()
        assert error['type'] == 'error' and error['subscription_id'] == 1
        socket.send_json({'type': 'subscribe', 'subscription_id': 2,
                          'path': '/api/v1/sessions/ses_example/turns/turn_example/message-stream', 'method': 'GET'})
        error = socket.receive_json()
        assert error['type'] == 'error' and error['subscription_id'] == 2
        assert calls == []


@pytest.mark.parametrize("path", [
    "/api/v1/mcp/events", "/api/v1/config/events/stream", "/api/v1/jobs/control/events",
    "/api/v1/debug/node/events", "/api/v1/sessions/ses_example/control/events",
    "/api/v1/sessions/ses_example/resources/events",
    "/api/v1/sessions/ses_example/threads/thr_example/history/events",
    "/api/v1/sessions/ses_example/threads/thr_example/transcript/events",
    "/api/gateway/config/events/stream", "/api/gateway/diagnostics/logs/stream",
])
def test_registered_business_observation_paths(path):
    assert api.is_realtime_subscription_path("GET", path)
    assert not api.is_realtime_subscription_path("GET", path + "/anything")
    assert not api.is_realtime_subscription_path("POST", path)


def test_ndjson_fragments_and_unicode_become_readable_json_frames(realtime_client):
    client, _, _ = realtime_client
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        socket.receive_json()
        subscribe(socket, 1, 23)
        assert socket.receive_json()["status"] == 200
        raw = socket.receive_text()
        assert json.loads(raw) == {"type": "event", "subscription_id": 1, "event": "changed", "id": "23",
                                   "data": {"text": "中文\n下一行"}}
        assert "中文" in raw and "data: " not in raw
        assert socket.receive_json() == {"type": "heartbeat", "subscription_id": 1}


def test_incomplete_source_record_is_an_explicit_subscription_error(realtime_client):
    client, _, _ = realtime_client
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        socket.receive_json()
        subscribe(socket, 1, 24)
        socket.receive_json()
        frame = socket.receive_json()
        assert frame["type"] == "error" and frame["subscription_id"] == 1
        assert "未完成 JSON" in frame["message"]


def test_invalid_source_id_fails_only_its_subscription(realtime_client):
    client, _, closed = realtime_client
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        socket.receive_json()
        subscribe(socket, 1, 7)
        socket.receive_json()
        socket.receive_json()
        subscribe(socket, 2, 25)
        assert socket.receive_json()["status"] == 200
        frame = socket.receive_json()
        assert frame["type"] == "error" and frame["subscription_id"] == 2
        assert "event、id 或 data 无效" in frame["message"]
        assert 7 not in closed
        subscribe(socket, 3, 8)
        assert socket.receive_json()["subscription_id"] == 3
        assert socket.receive_json()["subscription_id"] == 3


def test_suspended_subscription_requires_its_own_handshake_generation(realtime_client):
    client, calls, _ = realtime_client
    with authenticate(client) as socket:
        socket.send_json({"type": "auth", "token": "test-token"})
        assert socket.receive_json()["type"] == "ready"
        subscribe(socket, 1, 98)
        wait = socket.receive_json()
        assert wait["type"] == "waiting"
        assert socket.receive_json() == {**wait, "type": "resume"}
        socket.send_json({**wait, "type": "resume", "handshake_id": wait["handshake_id"] + 1})
        subscribe(socket, 2, 7)
        assert socket.receive_json()["subscription_id"] == 2
        assert socket.receive_json()["subscription_id"] == 2
        socket.send_json({**wait, "type": "resume"})
        assert socket.receive_json()["type"] == "headers"
        assert socket.receive_json()["id"] == "99"
        assert [call[0] for call in calls] == [98, 7]
