from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request
from starlette.responses import StreamingResponse

from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import GatewayAuthContext, verify_gateway_access
from app.gateway.credentials import FederationCredentialStore
from app.gateway.proxy_upstream import ProxyStreamingResponse, UpstreamResponseBody
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.server import workspace_proxy as workspace_proxy_module
from app.gateway.server.session_catalog import router as session_catalog_router
from app.gateway.server.workspace_proxy import (
    _http_client,
    _is_streaming_workspace_path,
    _proxy_workspace_request,
    _stream_invalidation,
    _stream_proxy_response,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
)
from tests.support.gateway_managed_backends import ProcessProbe

GATEWAY_ID = "gateway_" + "a" * 32
WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _hermetic_proxy_env(monkeypatch: pytest.MonkeyPatch):
    """R19 测试内 hermetic 修复：清掉本机代理环境变量。

    本文件用例不经外部网络；而环境的 NO_PROXY 含 IPv6 字面量（``::1``/
    ``[::1]``）会让用例内（或被测 gateway 代码内）构造的 httpx 客户端在
    代理解析时直接抛 ``InvalidURL: Invalid port: ':1]'``——属外部环境噪
    声混入测试。与 R18 对 gateway 会话上下文客户端的同类修复一致（任务
    书许可的 monkeypatch 清 ``*_proxy`` 做法）；清掉后客户端不取代理，
    与用例意图一致。
    """
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
class _StreamingResponse:
    def __init__(self) -> None:
        self.headers = {"content-type": "text/event-stream"}
        self.chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed = False

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        while True:
            chunk = await self.chunks.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def registry(tmp_path: Path) -> GatewayWorkspaceRegistry:
    result = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "workspaces.json")
    result.upsert(
        WorkspaceTarget(
            gateway_id=GATEWAY_ID,
            workspace_id=WORKSPACE_ID,
            name="stream",
            root_path=str(tmp_path / "workspace"),
            backend_url="http://127.0.0.1:41001",
            connection_kind="local",
        )
    )
    return result


def test_backend_route_change_invalidates_existing_lease(
    registry: GatewayWorkspaceRegistry,
) -> None:
    lease = registry.route_lease(WORKSPACE_ID)

    registry.upsert(
        WorkspaceTarget(
            gateway_id=GATEWAY_ID,
            workspace_id=WORKSPACE_ID,
            name="stream",
            root_path=registry.resolve(WORKSPACE_ID).root_path,
            backend_url="http://127.0.0.1:41002",
            connection_kind="local",
        ),
        activate=False,
    )

    assert lease.invalidated.is_set()
    assert registry.route_lease(WORKSPACE_ID).revision > lease.revision


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["jobs/control/events", "sessions/ses/threads/thr/history/events",
                                  "sessions/ses/control/events", "mcp/events", "debug/node/events",
                                  "sessions/ses/bootstrap"])
async def test_real_proxy_selects_observation_pool(registry: GatewayWorkspaceRegistry, path: str) -> None:
    used = []

    def respond(pool: str, request: httpx.Request) -> httpx.Response:
        used.append(pool)
        return httpx.Response(200, headers={"content-type": "application/x-ndjson"},
                              content=b'{"type":"heartbeat"}\n')

    async with (httpx.AsyncClient(transport=httpx.MockTransport(lambda r: respond("ordinary", r))) as ordinary,
                httpx.AsyncClient(transport=httpx.MockTransport(lambda r: respond("observation", r))) as observation):
        application = FastAPI()
        application.state.registry = registry
        application.state.http_client = ordinary
        application.state.streaming_http_client = observation
        request = Request({"type": "http", "method": "GET", "path": f"/api/v1/{path}",
            "query_string": b"", "headers": [(b"x-backyard-workspace-id", WORKSPACE_ID.encode())], "app": application})
        request.state.request_id = "req_observation_pool"
        response = await _proxy_workspace_request(path, request, auth=GatewayAuthContext(kind="local"),
                                                 include_credentials=False, request_body=b"")
        assert [chunk async for chunk in response.body_iterator] == [b'{"type":"heartbeat"}\n']
    assert used == ["ordinary" if path.endswith("bootstrap") else "observation"]
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "expected_actor"),
    [
        ("POST", "session-catalog/operations:enqueue", "local"),
        ("GET", "session-catalog/operations", "local"),
        ("PUT", "sessions/ses_example/threads/thr_example/archival", "local"),
        ("PUT", "sessions/ses_example/threads/thr_example/selection", None),
        ("GET", "session-catalog/snapshot", None),
        ("POST", "context/read", None),
        ("POST", "context/search", None),
    ],
)
async def test_navigation_actor_only_reaches_operation_routes(
    registry: GatewayWorkspaceRegistry,
    method: str,
    path: str,
    expected_actor: str | None,
) -> None:
    """真实 HTTPX header 构造不能把已认证身份变成非导航请求的幂等 scope。"""

    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.dependency_overrides[verify_gateway_access] = lambda: GatewayAuthContext(kind="local")
    application.state.gateway_id = GATEWAY_ID
    application.include_router(session_catalog_router)
    application.include_router(workspace_proxy_module.router)
    forwarded_headers: list[httpx.Headers] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        forwarded_headers.append(request.headers)
        return httpx.Response(200, content=b"upstream")

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://gateway") as client,
    ):
        application.state.registry = registry
        application.state.http_client = upstream
        payload = None
        if path.startswith("context/"):
            session_id = "ses_" + "a" * 32
            payload = {
                "resource_identity": str(session_resource_identity(WORKSPACE_ID, session_id)),
                "uri": session_resource_uri(WORKSPACE_ID, session_id),
                "scope": "workspace",
            }
            if path == "context/search":
                payload["query"] = "example"
        response = await client.request(method, f"/api/v1/{path}", json=payload, headers={
            "X-Backyard-Workspace-Id": WORKSPACE_ID,
            "X-Backyard-Navigation-Actor": "user:forged",
            "X-Request-ID": "req_navigation_scope",
        })

    assert response.status_code == 200
    assert response.content == b"upstream"
    assert len(forwarded_headers) == 1
    assert forwarded_headers[0].get("X-Backyard-Navigation-Actor") == expected_actor
    assert forwarded_headers[0]["X-Request-ID"] == "req_navigation_scope"
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rewritten_body",
    [
        pytest.param(b"", id="empty"),
        pytest.param('{"query":"中文长文本","scope":"workspace"}'.encode(), id="utf8"),
    ],
)
async def test_rewritten_body_uses_actual_content_length(
    registry: GatewayWorkspaceRegistry,
    rewritten_body: bytes,
) -> None:
    """typed owner 重写正文后，不能把原正文的长度继续交给 HTTPX。"""

    application = FastAPI()
    bodies: list[bytes] = []
    content_lengths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(await request.aread())
        content_lengths.append(request.headers["Content-Length"])
        return httpx.Response(200, content=b"upstream")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        application.state.registry = registry
        application.state.http_client = client
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/context/read",
                "query_string": b"",
                "headers": [
                    (b"x-backyard-workspace-id", WORKSPACE_ID.encode()),
                    (b"content-length", b"2"),
                ],
                "app": application,
            }
        )
        request._body = b"{}"
        request.state.request_id = "req_rewritten_body"
        response = await _proxy_workspace_request(
            "context/read",
            request,
            auth=None,
            include_credentials=False,
            request_body=rewritten_body,
        )
        assert isinstance(response, StreamingResponse)
        assert [chunk async for chunk in response.body_iterator] == [b"upstream"]

    assert response.status_code == 200
    assert bodies == [rewritten_body]
    assert content_lengths == [str(len(rewritten_body))]
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
async def test_sse_proxy_ends_immediately_when_route_is_invalidated(registry: GatewayWorkspaceRegistry) -> None:
    response = _StreamingResponse()
    lease = registry.route_lease(WORKSPACE_ID)
    stream = _stream_proxy_response(
        cast(httpx.Response, response),
        lease,
        None,
    )

    heartbeat = b": heartbeat\n\n"
    await response.chunks.put(heartbeat)
    assert await asyncio.wait_for(anext(stream), timeout=0.2) == heartbeat

    registry.invalidate_route(WORKSPACE_ID)
    terminal = await asyncio.wait_for(anext(stream), timeout=0.2)
    assert terminal == b": gateway-route-invalidated\n\n"
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(stream), timeout=0.2)
    assert response.closed is True


@pytest.mark.asyncio
async def test_ndjson_invalidation_interrupts_pending_write_and_releases_lease(
    registry: GatewayWorkspaceRegistry,
) -> None:
    upstream = _StreamingResponse()
    upstream.headers["content-type"] = "application/x-ndjson"
    lease = registry.acquire_route_reference(WORKSPACE_ID, streaming=True)
    stream = ProxyStreamingResponse(
        _stream_proxy_response(cast(httpx.Response, upstream), lease,
                               lambda: registry.release_route_reference(lease, streaming=True)),
        media_type="application/x-ndjson", invalidation=lambda: _stream_invalidation(lease),
    )
    pending = asyncio.Event()
    messages = []

    async def send(message):
        if message.get("more_body"):
            pending.set()
            await asyncio.Future()
        messages.append(message)

    async def receive():
        await asyncio.Future()

    await upstream.chunks.put(b'{"type":"heartbeat"}\n')
    serving = asyncio.create_task(stream({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send))
    await asyncio.wait_for(pending.wait(), timeout=1)
    registry.invalidate_route(WORKSPACE_ID)
    await asyncio.wait_for(serving, timeout=1)
    start, terminal = messages
    assert start["status"] == 200 and terminal["more_body"] is False
    assert json.loads(terminal["body"])["data"]["status"] == 503
    assert upstream.closed and registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
async def test_realtime_cancel_waits_for_upstream_read_cleanup_before_releasing_lease(
    registry: GatewayWorkspaceRegistry,
) -> None:
    read_pending, closing, finish, closed = (asyncio.Event() for _ in range(4))

    class PendingStream(_StreamingResponse):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            yield b'{"type":"heartbeat"}\n'
            read_pending.set()
            try:
                await asyncio.Future()
            finally:
                closing.set()
                await finish.wait()
                closed.set()

    upstream = PendingStream()
    upstream.headers["content-type"] = "application/x-ndjson"
    lease = registry.acquire_route_reference(WORKSPACE_ID, streaming=True)
    response = ProxyStreamingResponse(
        _stream_proxy_response(cast(httpx.Response, upstream), lease,
                               lambda: registry.release_route_reference(lease, streaming=True)),
        media_type="application/x-ndjson",
    )

    async def receive():
        await asyncio.Future()

    async def send(_message):
        return None

    serving = asyncio.create_task(response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send))
    try:
        async with asyncio.timeout(2):
            await read_pending.wait()
            serving.cancel()
            await closing.wait()
            # 实时 unsubscribe 后可能同时关闭 WebSocket；两个取消不能中断上游的关闭。
            serving.cancel()
            await asyncio.sleep(0)
            assert registry.route_reference_counts(WORKSPACE_ID) == (0, 1)
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await serving
    finally:
        finish.set()
        await asyncio.gather(serving, return_exceptions=True)
    assert closed.is_set() and upstream.closed
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
async def test_binary_proxy_forwards_chunks_and_closes_upstream() -> None:
    response = _StreamingResponse()
    stream = UpstreamResponseBody(cast(httpx.Response, response))

    await response.chunks.put(b"binary-")
    await response.chunks.put(b"download")
    await response.chunks.put(None)
    assert b"".join([chunk async for chunk in stream]) == b"binary-download"
    assert response.closed is True


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("sessions/ses_1/traces/stream", True),
        ("session-catalog/events/stream", True),
        ("workspace/files/events", True),
        ("resources/events", True),
        ("session-catalog/snapshot/events", True),
        ("persistent-tasks/events", True),
        ("sessions/ses/threads/thr/questions/events", True),
        ("jobs/control/events", True),
        ("sessions/ses/threads/thr/history/events", True),
        ("sessions/ses/control/events", True),
        ("mcp/events", True),
        ("debug/node/events", True),
        ("workspaces/ws/jobs/control/events", True),
        ("sessions/ses_1/threads/thr_1/transcript/events", True),
        ("sessions/ses_1/turns/job_1/message-stream", True),
        ("config/events", False),
        ("sessions/ses_1/bootstrap", False),
        ("sessions/ses_1/history", False),
    ],
)
def test_streaming_workspace_paths_use_explicit_classification(
    path: str,
    expected: bool,
) -> None:
    assert _is_streaming_workspace_path(path) is expected


@pytest.mark.asyncio
async def test_streaming_proxy_uses_dedicated_http_client() -> None:
    application = FastAPI()
    normal_client = httpx.AsyncClient()
    streaming_client = httpx.AsyncClient()
    application.state.http_client = normal_client
    application.state.streaming_http_client = streaming_client
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/sessions/ses_1/traces/stream",
            "app": application,
            "headers": [],
        }
    )

    try:
        assert _http_client(request) is normal_client
        assert _http_client(request, streaming=True) is streaming_client
    finally:
        await normal_client.aclose()
        await streaming_client.aclose()


@pytest.mark.asyncio
async def test_message_stream_preserves_missing_response_without_proxy_retry(
    registry: GatewayWorkspaceRegistry,
) -> None:
    application = FastAPI()
    calls: list[str] = []
    target = registry.upsert(
        WorkspaceTarget(
            gateway_id=GATEWAY_ID,
            workspace_id=WORKSPACE_ID,
            name="stream",
            root_path=registry.resolve(WORKSPACE_ID).root_path,
            backend_url="http://127.0.0.1:41001",
            connection_kind="local",
        ),
        runtime=WorkspaceRuntime(
            service_urls={"workspace_api": "http://127.0.0.1:41001"}
        ),
        activate=False,
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        assert registry.route_reference_counts(target.key) == (1, 0)
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(status_code=404, content=b"stream not ready")
        return httpx.Response(
            status_code=200,
            headers={"content-type": "text/event-stream"},
            content=b": stream-ready\n\n",
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    application.state.registry = registry
    application.state.http_client = client
    application.state.streaming_http_client = client
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/sessions/ses_1/turns/job_1/message-stream",
            "query_string": b"after_seq=0",
            "headers": [(b"x-backyard-workspace-id", WORKSPACE_ID.encode())],
            "app": application,
        }
    )
    request.state.request_id = "req_message_stream"

    try:
        response = await _proxy_workspace_request(
            "sessions/ses_1/turns/job_1/message-stream",
            request,
            auth=None,
            include_credentials=False,
        )
    finally:
        await client.aclose()

    assert response.status_code == 404
    assert response.body == b"stream not ready"
    assert registry.route_reference_counts(target.key) == (0, 0)
    assert calls == [
        "http://127.0.0.1:41001/api/v1/sessions/ses_1/turns/job_1/message-stream?after_seq=0",
    ]


@pytest.mark.parametrize("outcome", ["ready", "revoked", "cancelled", "removed", "timeout"])
async def test_federated_workspace_startup_reads(
    registry: GatewayWorkspaceRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(tmp_path))
    store = FederationCredentialStore(storage_path=tmp_path / "credentials/federation.json")
    peer = store.issue(connection_id="peer", peer_gateway_id="gateway_" + "b" * 32, issued_via_ssh_pairing=True)
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(workspace_proxy_module.router)
    app.state.registry = registry
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    paths = ["/api/v1/sessions", "/api/v1/session-catalog/snapshot/events", "/api/v1/config/events/stream"]
    headers = {"X-Backyard-Federation-Token": peer.token, "X-Backyard-Workspace-Id": WORKSPACE_ID}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as backend, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://target.test", headers=headers,
    ) as client:
        app.state.http_client = app.state.streaming_http_client = backend
        registry.begin_workspace_startup((WORKSPACE_ID,))
        baseline = len(registry._directory_observers)
        if outcome == "timeout":
            monkeypatch.setattr(workspace_proxy_module, "UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS", 0.1)
        reads = [asyncio.create_task(client.get(path)) for path in paths]
        try:
            async with asyncio.timeout(3):
                while len(registry._directory_observers) < baseline + len(paths):
                    if any(task.done() for task in reads):
                        pytest.fail(str([task.result() for task in reads if task.done()]))
                    await asyncio.sleep(0)
            assert not calls and registry.route_reference_counts(WORKSPACE_ID) == (0, 0)
            write = await client.post("/api/v1/sessions", json={})
            assert write.status_code == 503 and write.json()["detail"]["code"] == "workspace_starting"
            if outcome == "revoked":
                store.remove("peer")
            if outcome == "removed":
                registry.remove(WORKSPACE_ID)
            if outcome == "cancelled":
                for task in reads:
                    task.cancel()
            if outcome in ("ready", "revoked"):
                registry.finish_workspace_startup((WORKSPACE_ID,))
            results = await asyncio.wait_for(asyncio.gather(*reads, return_exceptions=True), 3)
            if outcome == "cancelled":
                assert all(isinstance(result, asyncio.CancelledError) for result in results)
            else:
                expected = {"ready": 200, "revoked": 401, "removed": 404, "timeout": 504}[outcome]
                assert all(isinstance(result, httpx.Response) and result.status_code == expected for result in results), results
            assert sorted(calls) == (sorted(paths) if outcome == "ready" else [])
            assert len(registry._directory_observers) == baseline
        finally:
            for task in reads:
                task.cancel()
            await asyncio.gather(*reads, return_exceptions=True)


@pytest.mark.asyncio
async def test_proxy_reports_startup_without_acquiring_route_references(
    registry: GatewayWorkspaceRegistry, managed_backend_factory,
) -> None:
    application = FastAPI()
    workspace_root = registry.resolve(WORKSPACE_ID).root_path
    target = WorkspaceTarget(
        gateway_id=GATEWAY_ID,
        workspace_id=WORKSPACE_ID, name="stream", root_path=workspace_root,
        backend_url="http://127.0.0.1:41003", connection_kind="local",
        managed=True, desired_running=True,
    )
    graph = managed_backend_factory((target,), backend_url=target.backend_url, process=ProcessProbe())

    registry.upsert(target, activate=False)
    registry.begin_workspace_startup((WORKSPACE_ID,))
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/workspace",
            "query_string": b"",
            "headers": [],
            "app": application,
        }
    )
    request.state.request_id = "req_restore_before_route"
    forwarded: list[str] = []

    async def handler(upstream_request: httpx.Request) -> httpx.Response:
        forwarded.append(str(upstream_request.url))
        return httpx.Response(200, content=b"restored-workspace")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        application.state.registry = registry
        application.state.http_client = client
        with pytest.raises(HTTPException) as rejected:
            await _proxy_workspace_request("workspace", request, auth=GatewayAuthContext(kind="local"),
                                           include_credentials=True)
        assert rejected.value.status_code == 503
        assert rejected.value.detail["code"] == "workspace_starting"
        assert rejected.value.detail["directory_cursor"] == registry.workspace_directory_cursor
        assert forwarded == []
        assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)

        graph.publish(registry)
        registry.finish_workspace_startup((WORKSPACE_ID,))
        response = await _proxy_workspace_request("workspace", request, auth=GatewayAuthContext(kind="local"),
                                                  include_credentials=True)
        assert isinstance(response, StreamingResponse)
        assert response.status_code == 200
        assert [chunk async for chunk in response.body_iterator] == [b"restored-workspace"]

    assert registry.has_runtime(WORKSPACE_ID) is True
    assert forwarded == ["http://127.0.0.1:41003/api/v1/workspace"]
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
async def test_proxy_bounds_hung_upstream_response_headers_and_releases_connection(
    registry: GatewayWorkspaceRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游接受连接却不回写响应头时，代理必须有界失败并取消上游请求。

    Gateway 的两个 httpx 客户端都不设读取超时（SSE 需要长期占用连接）。若不单独
    约束响应头等待，上游挂起会让浏览器请求永久挂起，代理任务与上游连接一起泄漏。
    """

    application = FastAPI()
    registry.upsert(
        WorkspaceTarget(
            gateway_id=GATEWAY_ID,
            workspace_id=WORKSPACE_ID,
            name="stream",
            root_path=registry.resolve(WORKSPACE_ID).root_path,
            backend_url="http://127.0.0.1:41001",
            connection_kind="local",
        ),
        runtime=WorkspaceRuntime(
            service_urls={"workspace_api": "http://127.0.0.1:41001"}
        ),
        activate=False,
    )

    released = asyncio.Event()
    entered = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        entered.set()
        try:
            # 模拟“已接受 TCP 但永不回写响应头”的上游。
            await asyncio.Event().wait()
        finally:
            released.set()
        raise AssertionError("上游挂起分支不应返回响应")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    application.state.registry = registry
    application.state.http_client = client
    application.state.streaming_http_client = client
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/workspace",
            "query_string": b"",
            "headers": [(b"x-backyard-workspace-id", WORKSPACE_ID.encode())],
            "app": application,
        }
    )
    request.state.request_id = "req_hung_upstream"
    monkeypatch.setattr(
        "app.gateway.server.workspace_proxy.UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS",
        0.2,
    )

    try:
        with pytest.raises(HTTPException) as captured:
            # 用测试侧上限把回归固定成确定性失败：若代理失去响应头超时，
            # 这里会抛 TimeoutError 而不是让整个用例挂死。
            await asyncio.wait_for(
                _proxy_workspace_request(
                    "workspace",
                    request,
                    auth=None,
                    include_credentials=False,
                ),
                timeout=2,
            )
    finally:
        await client.aclose()

    assert captured.value.status_code == 504
    assert "有限等待时间内未返回响应头" in str(captured.value.detail)
    assert entered.is_set() is True
    # 取消必须传导到上游请求，否则挂起的上游连接会随代理任务一起泄漏。
    await asyncio.wait_for(released.wait(), timeout=1)


@pytest.mark.asyncio
async def test_proxy_rejects_path_that_folds_out_of_v1_namespace(
    registry: GatewayWorkspaceRegistry,
) -> None:
    """%2e%2e 折叠逃出 /api/v1 命名空间必须响亮失败，不得静默转发到工作区后端。

    uvicorn 会把请求行里的 %2e%2e 解码成 ..，httpx 再按 RFC 3986 折叠点段，两者
    叠加会让 /api/v1/%2e%2e/%2e%2e/api/gateway/health 折叠成 /api/gateway/health。
    若代理不校验前缀，浏览器就能让 Gateway 把请求（含远程目标的联邦凭据）打到
    工作区后端的控制面命名空间。
    """

    application = FastAPI()
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=b"{}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    application.state.registry = registry
    application.state.http_client = client
    application.state.streaming_http_client = client
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/%2e%2e/%2e%2e/api/gateway/health",
            "headers": [(b"x-backyard-workspace-id", WORKSPACE_ID.encode())],
            "app": application,
        }
    )
    request.state.request_id = "req_traversal"

    try:
        with pytest.raises(HTTPException) as captured:
            await _proxy_workspace_request(
                "../../api/gateway/health",
                request,
                auth=None,
                include_credentials=False,
            )
    finally:
        await client.aclose()

    assert captured.value.status_code == 400
    # 越界既可能在归一阶段被识别为 .. 点段，也可能在规范化后越出前缀；
    # 两者都是同一道守卫的响亮拒绝，用例只要求拒绝原因明确。
    detail = str(captured.value.detail)
    assert "越出上游命名空间" in detail or "点段" in detail
    # 关键：没有任何请求被转发到上游。
    assert calls == []
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stream_proxy_releases_route_reference_under_anyio_cancellation(
    registry: GatewayWorkspaceRegistry, streaming: bool,
) -> None:
    """客户端断开触发 anyio task group 取消时，上游响应与路由引用仍必须被释放。

    uvicorn 声明 ASGI spec 2.3，starlette 的 StreamingResponse 用 anyio task group
    驱动响应体；客户端断开时 cancel scope 取消流任务，finally 里每个 await 都会
    立刻重新抛 CancelledError。清理若不做 shield，aclose 与 on_close 会被跳过，
    路由引用计数不归零，工作区重启/删除随后被「仍有代理引用」永久挡住。
    """

    import anyio

    closed = asyncio.Event()

    class _Upstream:
        def __init__(self) -> None:
            self.headers = {"content-type": "text/event-stream"}

        def aiter_bytes(self) -> AsyncIterator[bytes]:
            async def iterate():
                while True:
                    await asyncio.sleep(0.01)
                    yield b": tick\n\n"

            return iterate()

        async def aclose(self) -> None:
            closed.set()

    lease = registry.acquire_route_reference(WORKSPACE_ID, streaming=streaming)
    released: list[str] = []

    def on_close() -> None:
        released.append("on_close")
        registry.release_route_reference(lease, streaming=streaming)

    upstream = cast(httpx.Response, _Upstream())
    stream = (_stream_proxy_response(upstream, lease, on_close)
              if streaming else UpstreamResponseBody(upstream, on_close))
    disconnected = asyncio.Event()

    async def stream_response() -> None:
        async for _ in stream:
            await asyncio.sleep(0)

    async def wait_for_disconnect() -> None:
        await disconnected.wait()

    async with anyio.create_task_group() as task_group:

        async def wrap(func) -> None:
            await func()
            task_group.cancel_scope.cancel()

        task_group.start_soon(wrap, stream_response)
        await asyncio.sleep(0.1)
        disconnected.set()
        await wrap(wait_for_disconnect)

    assert await asyncio.wait_for(closed.wait(), timeout=1)
    assert released == ["on_close"]
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
async def test_body_close_waits_for_same_cleanup_before_releasing_reference(
    registry: GatewayWorkspaceRegistry,
) -> None:
    """HTTPX 提前置 closed 也不能跳过仍在结算的关闭任务。"""
    read_entered = asyncio.Event()
    close_entered = asyncio.Event()
    close_release = asyncio.Event()
    cancellations: list[asyncio.CancelledError] = []
    close_calls: list[str] = []

    class SlowClose(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            read_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as error:
                cancellations.append(error)
                raise
            yield b"unreachable"

        async def aclose(self) -> None:
            close_calls.append("close")
            close_entered.set()
            await close_release.wait()

    lease = registry.acquire_route_reference(WORKSPACE_ID, streaming=False)
    response = httpx.Response(200, stream=SlowClose())
    body = UpstreamResponseBody(response, lambda: registry.release_route_reference(lease, streaming=False))
    reader = asyncio.ensure_future(anext(aiter(body)))
    closer: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(read_entered.wait(), timeout=1)
        reader.cancel("原始取消")
        await asyncio.wait_for(close_entered.wait(), timeout=1)
        assert response.is_closed and registry.route_reference_counts(WORKSPACE_ID) == (1, 0)
        closer = asyncio.create_task(body.aclose())
        reader.cancel("重复取消")
        await asyncio.sleep(0)
        assert not reader.done() and not closer.done()
        close_release.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(reader, timeout=1)
        assert caught.value is cancellations[0]
        await asyncio.wait_for(closer, timeout=1)
        await body.aclose()
        assert close_calls == ["close"]
        assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)
    finally:
        close_release.set()
        reader.cancel()
        await asyncio.gather(reader, *([closer] if closer is not None else []), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
async def test_shared_cleanup_preserves_original_error_and_route_count(
    registry: GatewayWorkspaceRegistry, streaming: bool, close_fails: bool,
) -> None:
    primary = httpx.ReadError("原始读取错误")
    cleanup = OSError("原始关闭错误")
    close_calls: list[str] = []

    class FailingUpstream:
        def __init__(self) -> None:
            self.headers = {"content-type": "text/event-stream"}

        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            raise primary
            yield b"unreachable"

        async def aclose(self) -> None:
            close_calls.append("close")
            if close_fails:
                raise cleanup

    lease = registry.acquire_route_reference(WORKSPACE_ID, streaming=streaming)
    upstream = cast(httpx.Response, FailingUpstream())
    def release() -> None:
        registry.release_route_reference(lease, streaming=streaming)

    stream = (_stream_proxy_response(upstream, lease, release)
              if streaming else UpstreamResponseBody(upstream, release))
    with pytest.raises(OSError if close_fails else httpx.ReadError) as caught:
        _ = [chunk async for chunk in stream]
    assert caught.value is (cleanup if close_fails else primary)
    assert close_calls == ["close"]
    assert registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.asyncio
async def test_configuration_proxy_rejects_truncated_record_without_disclosure(
    registry: GatewayWorkspaceRegistry,
) -> None:
    response = httpx.Response(200, headers={"content-type": "application/x-ndjson"},
                              content=b'{"type":"event","data":{"secret":"unfinished')
    terminal, = [chunk async for chunk in _stream_proxy_response(
        response, registry.route_lease(WORKSPACE_ID),
    )]
    assert json.loads(terminal)["data"]["status"] == 422
    assert "未完成 JSON" in terminal.decode()
    assert b"secret" not in terminal and response.is_closed


@pytest.mark.asyncio
async def test_workspace_observation_stall_releases_route(
    registry: GatewayWorkspaceRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workspace_proxy_module, "REALTIME_STALL_SECONDS", 0.01)
    upstream = _StreamingResponse()
    upstream.headers["content-type"] = "application/x-ndjson"
    upstream.chunks.put_nowait(b'{"type":"heartbeat"}\n')
    lease = registry.acquire_route_reference(WORKSPACE_ID, streaming=True)
    delivered = [chunk async for chunk in _stream_proxy_response(
        cast(httpx.Response, upstream), lease,
        lambda: registry.release_route_reference(lease, streaming=True),
    )]

    heartbeat, terminal = map(json.loads, delivered)
    assert heartbeat == {"type": "heartbeat"}
    assert terminal["data"]["status"] == 504
    assert upstream.closed and registry.route_reference_counts(WORKSPACE_ID) == (0, 0)
