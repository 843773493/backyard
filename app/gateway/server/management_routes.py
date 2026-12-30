"""管理请求复用原 registry 的路由与引用；连接选择只在当前 Gateway 消费。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from urllib.parse import urlencode

from backyard_plugin_sdk.http import get_request_id
from fastapi import HTTPException
from starlette.requests import HTTPConnection, Request

from app.core.path_utils import get_gateway_root
from app.core.search_deadline import bounded_seconds
from app.gateway.auth import GatewayAuthContext
from app.gateway.credentials import FederationCredential, FederationCredentialStore
from app.gateway.protocol.proxy import is_realtime_subscription_path
from app.gateway.proxy_upstream import (
    UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
    ProxyStreamingResponse,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    send_upstream_request,
)
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceRouteLease
from app.gateway.registry.core import RemoteGatewayReference
from app.gateway.registry.routes import BackendManagementRoute
from app.protocol.event_stream import EVENT_NO_CACHE_HEADERS
from app.protocol.gateway_http import (
    ENTRY_GATEWAY_ID_HEADER,
    GATEWAY_READ_DEADLINE_HEADER,
    GATEWAY_REGISTRATION_ID_HEADER,
)
from app.protocol.request_lifetime import cancel_on_client_disconnect


@dataclass(frozen=True, slots=True)
class GatewayManagementRoute:
    base_url: str
    remote: bool
    headers: dict[str, str]
    leases: list[WorkspaceRouteLease]
    reference: RemoteGatewayReference
    management_routes: tuple[BackendManagementRoute, ...] = ()
    credential: FederationCredential = field(kw_only=True)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def connection_id(self) -> str:
        return self.reference.connection_id


async def wait_for_remote_read(
    request: Request, *, gateway_id: str, connection_id: str | None, workspace_id: str | None = None,
) -> float:
    """等待已核验的读取，返回本跳响应头截止时间。租约和凭据仍在等待后取得。"""
    raw = request.headers.get(GATEWAY_READ_DEADLINE_HEADER)
    registry: GatewayWorkspaceRegistry = request.app.state.registry
    if request.headers.get(ENTRY_GATEWAY_ID_HEADER, registry.gateway_id) != registry.gateway_id:
        raise LookupError("原入口 Gateway 已更换")

    def selected_connection():
        if workspace_id is None:
            return registry.connection_for_gateway(gateway_id, connection_id=connection_id)
        return registry.remote_connection_for_target(registry.resolve((gateway_id, workspace_id)), connection_id=connection_id)

    connection = selected_connection()
    registration = request.headers.get(GATEWAY_REGISTRATION_ID_HEADER, connection.registration_id)
    try:
        remaining = bounded_seconds(UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
                                    float(raw) if raw is not None else None, utc_now=time.time())
    except ValueError as error:
        raise HTTPException(400, "Gateway 读取期限无效") from error
    deadline = asyncio.get_running_loop().time() + remaining
    if remaining <= 0:
        raise HTTPException(504, "等待原 Gateway 连接超时")
    if registry.connection_state(connection.connection_id).status == "connected":
        registry.require_connection_access(connection.connection_id, expected_registration_id=registration)
        return deadline
    # 浏览器普通读取没有后端专用期限头，断开时只撤销本次等待。POST 的请求体仍要交给上游。
    disconnect = cancel_on_client_disconnect(request) if request.method in {"GET", "HEAD"} else nullcontext()
    try:
        async with disconnect:
            await registry.wait_for_connection_read(
                connection.connection_id, registration_id=registration, deadline=deadline,
            )
    except TimeoutError as error:
        raise HTTPException(504, "等待原 Gateway 连接超时") from error
    # 既要防止同名登记被替换，也要重新检查隐式选路是否仍然唯一。
    if selected_connection().registration_id != registration:
        raise LookupError("等待期间原 Gateway 连接已变化")
    return deadline


def check_management_route(request: HTTPConnection, route: GatewayManagementRoute) -> None:
    request.app.state.registry.require_remote_gateway_reference(route.reference)
    if any(lease.invalidated.is_set() for lease in route.leases):
        raise LookupError("Backend 管理路由已失效")


@contextmanager
def management_gateway_route(request: HTTPConnection, *, gateway_id: str,
                             gateway_connection_id: str | None, auth: GatewayAuthContext,
                             workspace_id: str | None = None,
                             streaming: bool | None = None) -> Iterator[GatewayManagementRoute | None]:
    registry = request.app.state.registry
    if not isinstance(registry, GatewayWorkspaceRegistry):
        raise TypeError("Gateway 原 registry 尚未初始化")
    if request.headers.get(ENTRY_GATEWAY_ID_HEADER, registry.gateway_id) != registry.gateway_id:
        raise LookupError("原入口 Gateway 已更换")
    registration_id = request.headers.get(GATEWAY_REGISTRATION_ID_HEADER)
    if gateway_id == registry.gateway_id:
        if gateway_connection_id is not None or registration_id is not None:
            raise ValueError("原生 Gateway 不能指定远端连接")
        yield None
        return
    if auth.kind == "federation":
        raise PermissionError("联邦入站请求禁止再次 Relay 到其它 Gateway")
    if workspace_id is not None:
        connection = registry.remote_connection_for_target(
            registry.resolve((gateway_id, workspace_id)), connection_id=gateway_connection_id,
        )
    else:
        connection = registry.connection_for_gateway(gateway_id, connection_id=gateway_connection_id)
    if streaming is None:
        streaming = request.scope["type"] == "websocket" or is_realtime_subscription_path(request.scope["method"], request.url.path)
    reference = registry.acquire_remote_gateway_reference(
        connection.connection_id, streaming=streaming, expected_registration_id=registration_id,
    )
    def check() -> None:
        try:
            check_management_route(request, route)
            if workspace_id is not None:
                registry.remote_connection_for_target(
                    registry.resolve((gateway_id, workspace_id)), connection_id=connection.connection_id,
                )
        except LookupError:
            route.stopped.set()
    try:
        credential = FederationCredentialStore(storage_path=get_gateway_root() / "credentials/federation.json").get(connection.connection_id)
        route = GatewayManagementRoute(reference.base_url, True, {"X-Request-ID": get_request_id(request),
            "X-Backyard-Federation-Token": credential.token, "X-Backyard-Target-Gateway-Id": gateway_id,
            "X-Backyard-Gateway-Id": registry.gateway_id}, [], reference, credential=credential)
        check_management_route(request, route)
        registry.add_directory_observer(check)
        try:
            yield route
        finally:
            registry.remove_directory_observer(check)
    finally:
        registry.release_remote_gateway_reference(reference, streaming=streaming)


async def remote_management_stream(
    request: Request, *, gateway_id: str, gateway_connection_id: str | None, auth: GatewayAuthContext,
) -> ProxyStreamingResponse | None:
    """本机不代理；远端沿原管理路由逐帧转发，连接引用随响应关闭。"""
    with ExitStack() as references:
        route = references.enter_context(management_gateway_route(
            request, gateway_id=gateway_id, gateway_connection_id=gateway_connection_id, auth=auth,
        ))
        if route is None:
            return None
        params = urlencode({key: value for key, value in request.query_params.items() if key != "gateway_connection_id"})
        client = request.app.state.streaming_http_client
        response = await send_upstream_request(client, client.build_request(
            "GET", route.base_url + request.url.path + ("?" + params if params else ""),
            headers={**route.headers, "Accept-Encoding": "identity"},
        ))
        body = UpstreamResponseBody(response, on_close=references.pop_all().close)
        try:
            response = await budgeted_realtime_response(response)
            if not response.is_success:
                raise HTTPException(response.status_code, "目标 Gateway 拒绝或无法提供诊断事件")
            if response.headers.get("content-type", "").partition(";")[0] != "application/x-ndjson":
                raise HTTPException(422, "远端诊断事件必须返回 NDJSON")
            return ProxyStreamingResponse(
                forward_realtime_body(body), media_type="application/x-ndjson",
                headers=EVENT_NO_CACHE_HEADERS, stopped=route.stopped, close=body.aclose,
            )
        except BaseException:
            await body.aclose()
            raise
