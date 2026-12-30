"""管理请求复用原 registry 的路由与引用；连接选择只在当前 Gateway 消费。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlencode

from backyard_plugin_sdk.http import get_request_id
from fastapi import HTTPException
from starlette.requests import HTTPConnection, Request

from app.core.path_utils import get_gateway_root
from app.core.search_deadline import bounded_seconds
from app.gateway.auth import GatewayAuthContext
from app.gateway.credentials import FederationCredential, FederationCredentialStore
from app.gateway.federation import request_remote_gateway_management
from app.gateway.protocol.proxy import is_realtime_subscription_path
from app.gateway.proxy_upstream import (
    UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
    ProxyStreamingResponse,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    send_upstream_request,
)
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.registry.core import RemoteGatewayReference
from app.gateway.registry.remote import GatewayRouteConflict, RemoteGatewayUnavailable
from app.protocol.event_stream import EVENT_NO_CACHE_HEADERS
from app.protocol.gateway_http import (
    ENTRY_GATEWAY_ID_HEADER,
    GATEWAY_READ_DEADLINE_HEADER,
    GATEWAY_REGISTRATION_ID_HEADER,
)
from app.protocol.http_operations import lookup_operation
from app.protocol.request_lifetime import cancel_on_client_disconnect


@dataclass(frozen=True, slots=True)
class GatewayManagementRoute:
    base_url: str
    headers: dict[str, str]
    reference: RemoteGatewayReference
    credential: FederationCredential = field(kw_only=True)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    deadline: float | None = field(default=None, kw_only=True)

    @asynccontextmanager
    async def response_budget(self) -> AsyncIterator[None]:
        """有限读取从等待原连接到收齐正文共用一个期限。写操作保留各自的交接语义。"""
        if self.deadline is None:
            yield
            return
        try:
            if self.deadline <= asyncio.get_running_loop().time():
                raise TimeoutError
            async with asyncio.timeout_at(self.deadline):
                yield
        except TimeoutError as error:
            raise HTTPException(504, "远端 Gateway 读取超时") from error

    @property
    def connection_id(self) -> str:
        return self.reference.connection_id


def read_deadline(request: Request, limit: float = UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS) -> float:
    raw = request.headers.get(GATEWAY_READ_DEADLINE_HEADER)
    try:
        remaining = bounded_seconds(limit, float(raw) if raw is not None else None, utc_now=time.time())
    except ValueError as error:
        raise HTTPException(400, "Gateway 读取期限无效") from error
    deadline = asyncio.get_running_loop().time() + remaining
    if remaining <= 0:
        raise HTTPException(504, "等待原 Gateway 连接超时")
    return deadline


async def wait_for_remote_read(
    request: Request,
    *,
    gateway_id: str,
    connection_id: str | None,
    workspace_id: str | None = None,
    limit: float = UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
) -> float:
    """等待已核验的读取，返回本跳响应头截止时间。租约和凭据仍在等待后取得。"""
    registry: GatewayWorkspaceRegistry = request.app.state.registry
    if request.headers.get(ENTRY_GATEWAY_ID_HEADER, registry.gateway_id) != registry.gateway_id:
        raise LookupError("原入口 Gateway 已更换")

    def selected_connection():
        if workspace_id is None:
            return registry.connection_for_gateway(gateway_id, connection_id=connection_id)
        return registry.remote_connection_for_target(
            registry.resolve((gateway_id, workspace_id)), connection_id=connection_id
        )

    connection = selected_connection()
    registration = request.headers.get(GATEWAY_REGISTRATION_ID_HEADER, connection.registration_id)
    deadline = read_deadline(request, limit)
    state = registry.connection_state(connection.connection_id)
    if state.status == "connected" or state.failure_scope == "rpc":
        registry.require_connection_access(connection.connection_id, expected_registration_id=registration)
        return deadline
    # 先缓存有限查询正文，断连监听不能与代理竞争 receive。已有常驻流由订阅 owner 负责取消。
    suspend = request.scope.get("suspend_handshake", nullcontext)
    try:
        async with asyncio.timeout_at(deadline):
            await request.body()
            async with cancel_on_client_disconnect(request), suspend():
                await registry.wait_for_connection_read(
                    connection.connection_id,
                    registration_id=registration,
                    deadline=deadline,
                )
    except TimeoutError as error:
        raise HTTPException(504, "等待原 Gateway 连接超时") from error
    # 既要防止同名登记被替换，也要重新检查隐式选路是否仍然唯一。
    registry.require_connection_access(connection.connection_id, expected_registration_id=registration)
    if selected_connection().registration_id != registration:
        raise LookupError("等待期间原 Gateway 连接已变化")
    if asyncio.get_running_loop().time() >= deadline:
        raise HTTPException(504, "等待原 Gateway 连接超时")
    return deadline


def check_management_route(request: HTTPConnection, route: GatewayManagementRoute) -> None:
    request.app.state.registry.require_remote_gateway_reference(route.reference)


async def management_gateway_route(
    references: ExitStack,
    request: HTTPConnection,
    *,
    gateway_id: str,
    gateway_connection_id: str | None,
    auth: GatewayAuthContext,
    workspace_id: str | None = None,
    streaming: bool | None = None,
) -> GatewayManagementRoute | None:
    registry = request.app.state.registry
    if not isinstance(registry, GatewayWorkspaceRegistry):
        raise TypeError("Gateway 原 registry 尚未初始化")
    if request.headers.get(ENTRY_GATEWAY_ID_HEADER, registry.gateway_id) != registry.gateway_id:
        raise LookupError("原入口 Gateway 已更换")
    registration_id = request.headers.get(GATEWAY_REGISTRATION_ID_HEADER)
    if gateway_id == registry.gateway_id:
        if gateway_connection_id is not None or registration_id is not None:
            raise ValueError("原生 Gateway 不能指定远端连接")
        return None
    if auth.kind == "federation":
        raise PermissionError("联邦入站请求禁止再次 Relay 到其它 Gateway")
    deadline = None
    operation = lookup_operation(request.method, request.url.path) if isinstance(request, Request) else None
    if isinstance(request, Request) and operation is None:
        raise HTTPException(404, "未登记的跨端操作")
    if streaming is None:
        streaming = request.scope["type"] == "websocket" or is_realtime_subscription_path(
            request.scope["method"], request.url.path
        )
    try:
        if (
            isinstance(request, Request)
            and operation
            and (
                operation[1] in {"read", "receipt"} or is_realtime_subscription_path(request.method, request.url.path)
            )
        ):
            deadline = await wait_for_remote_read(
                request,
                gateway_id=gateway_id,
                connection_id=gateway_connection_id,
                workspace_id=workspace_id,
            )
        return acquire_management_route(
            references,
            request,
            gateway_id=gateway_id,
            gateway_connection_id=gateway_connection_id,
            registration_id=registration_id,
            workspace_id=workspace_id,
            streaming=streaming,
            deadline=deadline,
        )
    except GatewayRouteConflict as error:
        raise HTTPException(409, str(error)) from error
    except RemoteGatewayUnavailable as error:
        raise HTTPException(503, f"Gateway 连接不可用: {error}") from error


def acquire_management_route(
    references: ExitStack,
    request: HTTPConnection,
    *,
    gateway_id: str,
    gateway_connection_id: str | None,
    registration_id: str | None,
    streaming: bool,
    deadline: float | None,
    workspace_id: str | None = None,
) -> GatewayManagementRoute:
    """等待后才取得引用。共享观察由自己的生命周期等待，不能重新读取订阅者的请求。"""
    registry: GatewayWorkspaceRegistry = request.app.state.registry
    if workspace_id is not None:
        connection = registry.remote_connection_for_target(
            registry.resolve((gateway_id, workspace_id)),
            connection_id=gateway_connection_id,
        )
    else:
        connection = registry.connection_for_gateway(gateway_id, connection_id=gateway_connection_id)
    reference = registry.acquire_remote_gateway_reference(
        connection.connection_id,
        streaming=streaming,
        expected_registration_id=registration_id,
    )
    references.callback(registry.release_remote_gateway_reference, reference, streaming=streaming)

    def check() -> None:
        try:
            check_management_route(request, route)
            if workspace_id is not None:
                registry.remote_connection_for_target(
                    registry.resolve((gateway_id, workspace_id)),
                    connection_id=connection.connection_id,
                )
        except LookupError:
            route.stopped.set()

    credentials = FederationCredentialStore(storage_path=get_gateway_root() / "credentials/federation.json")
    credential = credentials.get(connection.connection_id)
    route = GatewayManagementRoute(
        reference.base_url,
        {
            "X-Request-ID": get_request_id(request),
            "X-Backyard-Federation-Token": credential.token,
            "X-Backyard-Target-Gateway-Id": gateway_id,
            "X-Backyard-Gateway-Id": registry.gateway_id,
        },
        reference,
        credential=credential,
        deadline=deadline,
    )
    check_management_route(request, route)
    if deadline is not None:
        route.headers[GATEWAY_READ_DEADLINE_HEADER] = str(time.time() + deadline - asyncio.get_running_loop().time())
    registry.add_directory_observer(check)
    references.callback(registry.remove_directory_observer, check)
    return route


async def request_selected_gateway(
    request: Request,
    *,
    connection_id: str,
    method: Literal["GET", "POST", "DELETE"],
    path: str,
    request_id: str,
    payload: dict[str, object] | None = None,
    timeout_seconds: float = 45,
    workspace_id: str | None = None,
    implicit: bool = False,
) -> dict[str, object]:
    """仅供已验证本机令牌的管理入口。只给连接 ID 时由登记确定远端身份。"""
    registry: GatewayWorkspaceRegistry = request.app.state.registry
    connection = registry.remote_gateway_connection(connection_id)
    with ExitStack() as references:
        route = await management_gateway_route(
            references,
            request,
            gateway_id=connection.remote_gateway_id,
            gateway_connection_id=None if implicit else connection_id,
            auth=GatewayAuthContext(kind="local"),
            workspace_id=workspace_id,
        )
        if route is None or route.connection_id != connection_id:
            raise HTTPException(409, "原远端管理连接已变化")
        async with route.response_budget():
            result = await request_remote_gateway_management(
                gateway_url=route.base_url,
                credential=route.credential,
                method=method,
                path=path,
                request_id=request_id,
                payload=payload,
                timeout_seconds=timeout_seconds,
                read_deadline=route.headers.get(GATEWAY_READ_DEADLINE_HEADER),
            )
        check_management_route(request, route)
        return result


async def remote_management_stream(
    request: Request,
    *,
    gateway_id: str,
    gateway_connection_id: str | None,
    auth: GatewayAuthContext,
) -> ProxyStreamingResponse | None:
    """本机不代理；远端沿原管理路由逐帧转发，连接引用随响应关闭。"""
    with ExitStack() as references:
        route = await management_gateway_route(
            references,
            request,
            gateway_id=gateway_id,
            gateway_connection_id=gateway_connection_id,
            auth=auth,
        )
        if route is None:
            return None
        params = urlencode(
            {key: value for key, value in request.query_params.items() if key != "gateway_connection_id"}
        )
        client = request.app.state.streaming_http_client
        response = await send_upstream_request(
            client,
            client.build_request(
                "GET",
                route.base_url + request.url.path + ("?" + params if params else ""),
                headers={**route.headers, "Accept-Encoding": "identity"},
            ),
        )
        body = UpstreamResponseBody(response, on_close=references.pop_all().close)
        try:
            response = await budgeted_realtime_response(response)
            if not response.is_success:
                raise HTTPException(response.status_code, "目标 Gateway 拒绝或无法提供诊断事件")
            if response.headers.get("content-type", "").partition(";")[0] != "application/x-ndjson":
                raise HTTPException(422, "远端诊断事件必须返回 NDJSON")
            return ProxyStreamingResponse(
                forward_realtime_body(body),
                media_type="application/x-ndjson",
                headers=EVENT_NO_CACHE_HEADERS,
                stopped=route.stopped,
                close=body.aclose,
            )
        except BaseException:
            await body.aclose()
            raise
