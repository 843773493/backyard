"""传输拒绝保留原分类与诊断，普通工具错误不复制原生路径。"""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from app.abstractions.session_context import (
    SessionContextCursorError,
    SessionContextSearchBudgetError,
    SessionContextSearchPatternError,
    WorkspaceSessionContextAccessError,
)
from app.schemas.internal_v2.session_context import SessionContextSearchRequest
from app.schemas.internal_v2.session_fork_transfer import SessionForkTransferRequest
from app.services.infrastructure.gateway_client_common import (
    MODEL_RECOVERABLE_HTTP_STATUSES,
    GatewayCall,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from tests.unit.services.infrastructure.gateway_clients.test_gateway_session_context_client import (
    _read_request,
)
from tests.unit.services.infrastructure.gateway_clients.test_gateway_session_context_client import (
    gateway_clients as gateway_clients,  # noqa: PLC0414
)
from tests.unit.services.infrastructure.gateway_clients.test_gateway_session_context_client import (
    gateway_fork_request as gateway_fork_request,  # noqa: PLC0414
)


@pytest.fixture
def context_operation(
    request: pytest.FixtureRequest, gateway_clients: list[GatewaySessionContextClient],
    gateway_fork_request: SessionForkTransferRequest,
) -> Callable[[], Awaitable[object]]:
    client = GatewaySessionContextClient(local_token_supplier=lambda: "transport-test")
    gateway_clients.append(client)
    read = _read_request("ws_query")
    if request.param == "read":
        return lambda: client.read_resource_context(read)
    if request.param == "search":
        search = SessionContextSearchRequest(
            **read.model_dump(include={"resource_identity", "uri", "scope"}), query="needle",
        )
        return lambda: client.search_resource_context(search)
    if request.param == "inventory":
        return client.list_gateway_workspaces
    assert request.param == "fork"
    return lambda: client.fork_transfer(gateway_fork_request)


@pytest.mark.parametrize("context_operation,native_path", [
    ("read", "/private/context/connection.sock"),
    ("search", r"C:\private\context\connection.sock"),
    ("fork", r"\\private\context\connection.sock"),
], indirect=["context_operation"])
async def test_connection_failure_keeps_original_cause_and_request_without_public_path(
    context_operation: Callable[[], Awaitable[object]], native_path: str,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    failure = httpx.ConnectError(f"Cannot open {native_path}")
    requests: list[dict[str, object]] = []

    async def fail(_client, method, url, **kwargs):
        requests.append(copy.deepcopy({"method": method, "url": url, **kwargs}))
        raise failure

    monkeypatch.setattr(httpx.AsyncClient, "request", fail)
    for _ in range(2):
        with pytest.raises(WorkspaceSessionContextAccessError) as caught:
            await context_operation()
        public = str(caught.value)
        assert native_path not in public and "private" not in public
        assert "stage=connection" in public and "error_type=ConnectError" in public
        assert "path=/api/gateway/federation/relay" in public and "request_id=" in public
        assert caught.value.__cause__ is failure
    # 两次独立调用各有自己的传输期限，业务身份、正文及其余请求头保持一致。
    deadlines = [float(item["headers"].pop("X-Backyard-Gateway-Read-Deadline")) for item in requests]
    assert 0 < deadlines[0] <= deadlines[1]
    assert requests[0] == requests[1]
    assert any(record.exc_info and record.exc_info[1] is failure for record in caplog.records)


@pytest.mark.parametrize("context_operation", ["read", "fork", "inventory"], indirect=True)
@pytest.mark.parametrize("status,body,expected_codes", [
    (404, {"detail": "Gateway 工作区不存在: /private/context/workspace"}, ()),
    (409, {"detail": {
        "code": "federation-target-owner-rejected", "message": r"C:\private\context\response",
        "detail": {"owner": "resource_uri_resolver", "code": "snapshot_unavailable", "path": "/private/context"},
    }}, ("federation-target-owner-rejected", "owner=resource_uri_resolver", "owner_code=snapshot_unavailable")),
    (409, {"detail": {
        "code": "federation-target-owner-rejected", "message": "/private/context",
        "detail": {"owner": "context_revision", "code": "snapshot_changed", "actual_revision": "/private/context"},
    }}, ("federation-target-owner-rejected", "owner=context_revision", "owner_code=snapshot_changed")),
    (500, {"detail": {"code": "federation-channel-closed", "message": "/private/context"}}, ("federation-channel-closed",)),
    (503, "<html>failed to open /private/context/response</html>", ()),
    (409, {"detail": {"code": "/private/context/code", "detail": {"owner": "/private/context"}}}, ()),
    (409, {"detail": {"code": "federation-target-owner-rejected", "detail": {
        "owner": "resource_uri_resolver", "code": "/private/context/unknown",
    }}}, ("federation-target-owner-rejected",)),
    (409, {"detail": {"code": "federation-target-owner-rejected", "detail": {
        "owner": "/private/context/owner", "code": "snapshot_changed",
    }}}, ("federation-target-owner-rejected",)),
    (307, ["/private/context/redirect"], ()),
])
async def test_http_failure_preserves_status_and_registered_codes_with_raw_log_only(
    context_operation: Callable[[], Awaitable[object]], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, status: int, body: object, expected_codes: tuple[str, ...],
) -> None:
    responses: list[httpx.Response] = []

    async def respond(_client, method, url, **kwargs):
        request_id = kwargs["headers"].get("X-Request-ID")
        error_body = {**body, "request_id": request_id} if isinstance(body, dict) else body
        response = httpx.Response(
            status, request=httpx.Request(method, url, headers=kwargs["headers"]),
            **({"text": body} if isinstance(body, str) else {"json": error_body}),
            headers={"X-Request-ID": request_id} if request_id is not None else {},
        )
        responses.append(response)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "request", respond)
    with pytest.raises(RuntimeError) as caught:
        await context_operation()
    public = str(caught.value)
    assert "private" not in public
    assert f"status={status}" in public and "stage=http_response" in public
    assert "request_id=" in public and "fork_response_protocol_invalid" not in public
    assert isinstance(caught.value, WorkspaceSessionContextAccessError) is (status in MODEL_RECOVERABLE_HTTP_STATUSES)
    assert caught.value.__cause__ is None
    if "X-Request-ID" not in responses[0].request.headers:
        expected_codes = ()  # 未绑定调用身份的 inventory 请求不接受远端业务错误码。
    assert all(code in public for code in expected_codes)
    if not expected_codes:
        assert ", code=" not in public
    if not any(code.startswith("owner=") for code in expected_codes):
        assert ", owner=" not in public and "owner_code=" not in public
    if status == 404:
        assert "Gateway 工作区不存在或目标资源不可访问" in public
    assert any(responses[0].text[:2000] in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("context_operation", ["read", "search", "fork", "inventory"], indirect=True)
@pytest.mark.parametrize("owner,code", [
    ("resource_uri_resolver", "snapshot_unavailable"),
    ("context_revision", "snapshot_changed"),
])
@pytest.mark.parametrize("identity", ["valid", "body_drift", "header_drift", "body_missing", "header_missing"])
async def test_context_error_codes_require_matching_response_identity(
    context_operation: Callable[[], Awaitable[object]], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, owner: str, code: str, identity: str,
) -> None:
    responses: list[httpx.Response] = []

    async def respond(_client, method, url, **kwargs):
        request_id = kwargs["headers"].get("X-Request-ID")
        payload = {
            "request_id": "other" if identity == "body_drift" else request_id,
            "detail": {"code": "federation-target-owner-rejected", "detail": {
                "owner": owner, "code": code, "message": "/private/context/identity",
            }},
        }
        headers = {"X-Request-ID": "other" if identity == "header_drift" else request_id} if request_id is not None else {}
        if identity == "body_missing":
            del payload["request_id"]
        if identity == "header_missing":
            headers.pop("X-Request-ID", None)
        response = httpx.Response(409, request=httpx.Request(method, url, headers=kwargs["headers"]), json=payload, headers=headers)
        responses.append(response)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "request", respond)
    with pytest.raises(WorkspaceSessionContextAccessError) as caught:
        await context_operation()
    public = str(caught.value)
    if identity == "valid" and "X-Request-ID" in responses[0].request.headers:
        assert f", owner={owner}, owner_code={code}" in public
        assert ", code=federation-target-owner-rejected" in public
    else:
        assert ", code=" not in public and ", owner=" not in public and "owner_code=" not in public
    assert "private" not in public and "stage=http_response, status=409" in public
    assert any(responses[0].text[:2000] in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("context_operation,expects_pattern", [
    ("read", False), ("search", True), ("fork", False), ("inventory", False),
], indirect=["context_operation"])
@pytest.mark.parametrize("mutation", ["valid", "body_id", "header_id", "owner", "code", "reason", "message", "status"])
@pytest.mark.parametrize("error_type", [SessionContextSearchPatternError, SessionContextSearchBudgetError])
async def test_context_input_error_rehydrates_only_original_owner_and_request(
    context_operation: Callable[[], Awaitable[object]], monkeypatch: pytest.MonkeyPatch, mutation: str, expects_pattern: bool,
    error_type: type[SessionContextSearchPatternError | SessionContextSearchBudgetError],
) -> None:
    original = error_type("原上下文查询拒绝")
    requests: list[httpx.Request] = []

    async def respond(_client, method, url, **kwargs):
        request_id = kwargs["headers"].get("X-Request-ID")
        detail: dict[str, object] = {**original.detail()}
        if mutation in {"owner", "code", "reason"}:
            detail[mutation] = "unregistered"
        elif mutation == "message":
            detail["message"] = {"private": "/private/context"}
        request = httpx.Request(method, url, headers=kwargs["headers"])
        requests.append(request)
        return httpx.Response(500 if mutation == "status" else 409,
            request=request,
            json={"request_id": "other" if mutation == "body_id" else request_id,
                  "detail": {"code": "federation-target-owner-rejected", "detail": detail}},
            headers={"X-Request-ID": "other" if mutation == "header_id" else request_id} if request_id is not None else {})

    monkeypatch.setattr(httpx.AsyncClient, "request", respond)
    expected_exception = (error_type if mutation == "valid" and expects_pattern
                          else RuntimeError if mutation == "status" else WorkspaceSessionContextAccessError)
    with pytest.raises(expected_exception) as caught:
        await context_operation()
    assert type(caught.value) is expected_exception
    if isinstance(caught.value, (SessionContextSearchPatternError, SessionContextSearchBudgetError)):
        assert caught.value.detail() == original.detail()
        assert f"request_id={requests[0].headers['X-Request-ID']}" in caught.value.__notes__[0]
    else:
        assert "原上下文查询拒绝" not in str(caught.value) and "/private/context" not in str(caught.value)


@pytest.mark.parametrize("context_operation,expects_cursor", [
    ("read", True), ("search", True), ("fork", False), ("inventory", False),
], indirect=["context_operation"])
@pytest.mark.parametrize("mutation", ["valid", "body_id", "header_id", "owner", "code", "reason", "message", "status"])
async def test_context_cursor_error_rehydrates_only_for_original_read_or_search(
    context_operation: Callable[[], Awaitable[object]], monkeypatch: pytest.MonkeyPatch, mutation: str, expects_cursor: bool,
) -> None:
    original = SessionContextCursorError("position_out_of_bounds", "cursor offset 越界: offset=9 total=2")
    requests: list[httpx.Request] = []

    async def respond(_client, method, url, **kwargs):
        request_id = kwargs["headers"].get("X-Request-ID")
        detail: dict[str, object] = {**original.detail()}
        if mutation in {"owner", "code"}:
            detail[mutation] = "other"
        elif mutation in {"reason", "message"}:
            detail[mutation] = {"invalid": "value"}
        request = httpx.Request(method, url, headers=kwargs["headers"])
        requests.append(request)
        return httpx.Response(500 if mutation == "status" else 409, request=request,
            json={"request_id": "other" if mutation == "body_id" else request_id,
                  "detail": {"code": "federation-target-owner-rejected", "detail": detail}},
            headers={"X-Request-ID": "other" if mutation == "header_id" else request_id} if request_id is not None else {})

    monkeypatch.setattr(httpx.AsyncClient, "request", respond)
    expected = (SessionContextCursorError if mutation == "valid" and expects_cursor
                else RuntimeError if mutation == "status" else WorkspaceSessionContextAccessError)
    with pytest.raises(expected) as caught:
        await context_operation()
    assert type(caught.value) is expected
    if isinstance(caught.value, SessionContextCursorError):
        assert caught.value.detail() == original.detail()
        assert f"request_id={requests[0].headers['X-Request-ID']}" in caught.value.__notes__[0]
    else:
        assert str(original) not in str(caught.value)


async def test_gateway_reuses_recent_socket_but_retires_it_before_server_idle_close(
    gateway_clients: list[GatewaySessionContextClient], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GatewaySessionContextClient(local_token_supplier=lambda: "transport-test")
    gateway_clients.append(client)
    now = 0.0
    connections: list[httpcore.AsyncMockStream] = []

    async def connect(*args, **kwargs) -> httpcore.AsyncMockStream:
        stream = httpcore.AsyncMockStream([b"HTTP/1.1 204 No Content\r\n\r\n"] * 2)
        connections.append(stream)
        return stream

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    monkeypatch.setattr("httpcore._async.http11.time", SimpleNamespace(monotonic=lambda: now))
    path = "/api/gateway/internal/channels/context"
    for now in (0.0, 1.0):
        await client.requests.request(GatewayCall.POST, path, json_body={})
    assert len(connections) == 1

    # 服务端从发完响应开始计时，客户端稍后才归还连接，此时还可能没观察到断开。
    now += 4.999
    await connections[0].aclose()
    response, _ = await client.requests.request(GatewayCall.POST, path, json_body={})
    assert response.status_code == 204
    assert len(connections) == 2
