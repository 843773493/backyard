"""管理请求复用原 registry 的路由与引用；连接选择只在当前 Gateway 消费。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlencode

from backyard_plugin_sdk.http import get_request_id
from fastapi import HTTPException
from starlette.requests import HTTPConnection, Request

from app.core.path_utils import get_gateway_root
from app.gateway.auth import GatewayAuthContext
from app.gateway.credentials import FederationCredential, FederationCredentialStore
from app.gateway.protocol.proxy import is_realtime_subscription_path
from app.gateway.proxy_upstream import (
    ProxyStreamingResponse,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    send_upstream_request,
)
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceRouteLease
from app.gateway.registry.routes import BackendManagementRoute
from app.protocol.event_stream import EVENT_NO_CACHE_HEADERS


@dataclass(frozen=True, slots=True)
class GatewayManagementRoute:
    base_url: str
    remote: bool
    headers: dict[str, str]
    leases: list[WorkspaceRouteLease]
    connection_id: str | None = None
    connection_identity: tuple[object, object] | None = None
    management_routes: tuple[BackendManagementRoute, ...] = ()
    credential: FederationCredential = field(kw_only=True)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)


def check_management_route(request: HTTPConnection, route: GatewayManagementRoute) -> None:
    if route.connection_id is not None:
        registry = request.app.state.registry
        current = registry.remote_gateway_route_identity(route.connection_id)
        if route.connection_identity is None or any(before is not after for before, after in zip(route.connection_identity, current, strict=True)):
            raise LookupError("远端 Gateway 管理路由已换代，请重新发现原目标")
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
    if gateway_id == registry.gateway_id:
        if gateway_connection_id is not None:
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
        connections = [connection for connection in registry.remote_gateway_connections()
                       if connection.remote_gateway_id == gateway_id
                       and (gateway_connection_id is None or connection.connection_id == gateway_connection_id)]
        if len(connections) != 1:
            raise LookupError("目标 Gateway 管理连接不能唯一确定，请明确 gateway_connection_id")
        connection = connections[0]
    credential = FederationCredentialStore(storage_path=get_gateway_root() / "credentials/federation.json").get(connection.connection_id)
    identity = registry.remote_gateway_route_identity(connection.connection_id)
    if streaming is None:
        streaming = request.scope["type"] == "websocket" or is_realtime_subscription_path(request.scope["method"], request.url.path)
    reference = registry.acquire_remote_gateway_reference(connection.connection_id, streaming=streaming)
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
        route = GatewayManagementRoute(reference.base_url, True, {"X-Request-ID": get_request_id(request),
            "X-Backyard-Federation-Token": credential.token, "X-Backyard-Target-Gateway-Id": gateway_id,
            "X-Backyard-Gateway-Id": registry.gateway_id}, [], connection.connection_id, identity, credential=credential)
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
