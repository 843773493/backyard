"""具名服务 HTTP／流路由；只选择原实例，不启动代码或重放请求。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterable, Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Annotated
from urllib.parse import unquote

import httpx
from backyard_plugin_sdk.http import get_request_id
from backyard_plugin_sdk.mcp import mcp_request_invocation, verify_mcp_sender
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import TypeAdapter
from starlette.requests import HTTPConnection
from starlette.types import Message, Receive, Scope, Send
from starlette.websockets import WebSocketState
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.core.async_channel import close_channel, run_channel
from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
)
from app.gateway.federation.channel import FederationChannelSession
from app.gateway.proxy_upstream import (
    GATEWAY_PROXY_DROPPED_HEADERS,
    ProxyStreamingResponse,
    UpstreamResponseBody,
    budgeted_realtime_response,
    build_upstream_url,
    filter_hop_by_hop_headers,
    forward_realtime_body,
    parse_target_gateway_id,
    relay_websocket_client_to_upstream,
    relay_websocket_upstream_to_client,
    send_upstream_request,
)
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    PluginObservationUnavailable,
    PluginServiceEndpoint,
)
from app.gateway.server.management_routes import management_gateway_route
from app.protocol.event_stream import (
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
)
from app.protocol.federation import FederationError
from app.protocol.gateway_http import (
    EXECUTION_BOUND_MCP_SERVICE,
    GATEWAY_REGISTRATION_ID_HEADER,
    REVERSE_DESKTOP_CHANNEL_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.protocol.http_operations import http_operation
from app.protocol.realtime import (
    PLUGIN_REALTIME_MAX_LINE_BYTES,
    REALTIME_ERROR_EVENT,
    REALTIME_STALL_SECONDS,
    RealtimeLines,
    realtime_frame,
)
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginTarget,
    ReverseDesktopChannelDTO,
)

router = APIRouter()
logger = logging.getLogger(__name__)
BINDING_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/services/{service_id}/{path:path}"
SERVICE_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/instances/{instance_id}/services/{service_id}/{path:path}"
BINDING_DEBUG_RUNTIME_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/debug-runtime"
INSTANCE_DEBUG_RUNTIME_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/instances/{instance_id}/debug-runtime"
_workspace_id_adapter = TypeAdapter(CanonicalWorkspaceId)
_OBSERVATION = re.compile(r"observations/([a-z][a-z0-9_-]{0,63})/events")
_RESOURCE_STREAM_READY_TIMEOUT_SECONDS = 15


@dataclass(frozen=True, slots=True)
class PluginServiceProxyPolicy:
    resource_stream: bool = False
    native_headers: Callable[[HTTPConnection, GatewayAuthContext], dict[str, str]] | None = None


PluginServiceProxyPolicies = Mapping[tuple[str, str], Callable[[str, str, str], PluginServiceProxyPolicy]]
_DEFAULT_POLICY = PluginServiceProxyPolicy()


def register_service_plugin_proxy(app: FastAPI, policies: PluginServiceProxyPolicies) -> None:
    app.state.plugin_service_proxy_policies = policies
    app.include_router(router)


@dataclass(frozen=True, slots=True)
class _ServiceRoute:
    url: httpx.URL
    headers: dict[str, str]
    stopped: asyncio.Event
    instance_id: str
    gateway_id: str
    remote: bool = False
    package_digest: str | None = field(default=None, kw_only=True)
    mcp_peer: str | None = field(default=None, kw_only=True)
    reverse: FederationChannelSession | None = field(default=None, kw_only=True)
    debug_ready: dict[str, object] | None = field(default=None, kw_only=True)


async def plugin_gateway_route(references: ExitStack, request: Request, payload: PluginTarget,
                   auth: GatewayAuthContext) -> _ServiceRoute | None:
    remote = await management_gateway_route(
        references,
        request,
        gateway_id=payload.gateway_id,
        gateway_connection_id=payload.gateway_connection_id,
        auth=auth,
    )
    if remote is not None:
        return _ServiceRoute(httpx.URL(remote.base_url + request.url.path), remote.headers,
            remote.stopped, "", payload.gateway_id, True)
    return None


async def _wait_for_resource_endpoint(request: Request, owner: GatewayPluginRuntime,
                                      binding: PluginBinding, service_id: str) -> PluginServiceEndpoint:
    endpoint: PluginServiceEndpoint | None = None
    disconnected = False

    async def resolve() -> None:
        nonlocal endpoint
        endpoint = await owner.wait_for_service_endpoint(binding, service_id=service_id)

    async def watch_disconnect() -> None:
        nonlocal disconnected
        while (await request.receive())["type"] != "http.disconnect":
            pass
        disconnected = True

    try:
        async with asyncio.timeout(_RESOURCE_STREAM_READY_TIMEOUT_SECONDS):
            await run_channel(resolve(), watch_disconnect())
    except TimeoutError as error:
        raise HTTPException(503, f"等待插件服务就绪超时: {binding.package_id}/{binding.plugin_id}, "
                            f"workspace_id={binding.workspace_id}") from error
    if disconnected:
        raise HTTPException(499, "等待插件服务就绪时订阅端已断开")
    assert endpoint is not None
    return endpoint


async def _route(references: ExitStack, connection: HTTPConnection, auth: GatewayAuthContext, *, package_id: str,
           plugin_id: str, workspace_id: str | None, package_version: str | None,
           instance_id: str | None, service_id: str, path: str, websocket: bool = False,
           observation_id: str | None = None, bounded_stream: bool = False,
           policy: PluginServiceProxyPolicy = _DEFAULT_POLICY, debug_control: bool = False) -> _ServiceRoute:
    registry = connection.app.state.registry
    header_gateway = parse_target_gateway_id(connection.headers.get(TARGET_GATEWAY_ID_HEADER))
    query_gateway = parse_target_gateway_id(connection.query_params.get("target_gateway_id"))
    if header_gateway and query_gateway and header_gateway != query_gateway:
        raise ValueError("插件服务目标 Gateway 头部与查询冲突")
    gateway_id = header_gateway or query_gateway or registry.gateway_id
    header_connection = connection.headers.get("X-Backyard-Gateway-Connection-Id")
    query_connection = connection.query_params.get("gateway_connection_id") if websocket else None
    if header_connection is not None and query_connection is not None and header_connection != query_connection:
        raise ValueError("插件服务 Gateway 连接头部与查询冲突")
    connection_id = header_connection if header_connection is not None else query_connection
    routing_params = {"token", "target_gateway_id"}
    if websocket:
        routing_params.add("gateway_connection_id")
    reverse = remote = None
    channel_id = connection.headers.get(REVERSE_DESKTOP_CHANNEL_HEADER)
    if channel_id is not None:
        if (auth.kind != "local" or not connection_id or gateway_id == registry.gateway_id or debug_control
                or (package_id, plugin_id, service_id) != EXECUTION_BOUND_MCP_SERVICE
                or websocket or bounded_stream or connection.method not in {"GET", "POST", "DELETE"}):
            raise PermissionError("反向通道只接受来源工作区的桌面 MCP 请求")
        reverse = connection.app.state.federation_rpc_service.desktop_channel(ReverseDesktopChannelDTO(
            gateway_id=gateway_id, gateway_connection_id=connection_id, reverse_channel_id=channel_id))
    else:
        remote = await management_gateway_route(
            references,
            connection,
            gateway_id=gateway_id,
            gateway_connection_id=connection_id,
            auth=auth,
            workspace_id=workspace_id,
            streaming=websocket or bounded_stream,
        )
    query = [(key, value) for key, value in connection.query_params.multi_items() if key not in routing_params]
    headers = {key: value for key, value in connection.headers.items()
               if key.lower() in {"content-type", "content-encoding", "accept", "last-event-id", "mcp-session-id", "mcp-protocol-version", "x-backyard-plugin-instance-id", "x-backyard-workspace-id"}}
    if bounded_stream:
        headers["Accept-Encoding"] = "identity"
    caller_workspace_id = connection.headers.get("X-Backyard-Workspace-Id")
    if caller_workspace_id is not None:
        _workspace_id_adapter.validate_python(caller_workspace_id)
        if (workspace_id is not None or observation_id is not None) and caller_workspace_id != workspace_id:
            raise ValueError("插件实例与请求工作区不一致")
    header_instance = connection.headers.get("X-Backyard-Plugin-Instance-Id")
    if instance_id is not None and header_instance is not None and instance_id != header_instance:
        raise ValueError("插件实例路径与请求头身份冲突")
    selected_instance = instance_id or header_instance
    expected_digest = connection.headers.get("X-Backyard-Plugin-Package-Digest")
    mcp_peer = None
    if (package_id, plugin_id, service_id) == EXECUTION_BOUND_MCP_SERVICE:
        if not isinstance(connection, Request) or workspace_id is not None or not caller_workspace_id or path:
            raise PermissionError("受管 MCP 需要工作区执行入口及 Gateway 级服务")
        if auth.kind == "local":
            source_gateway = registry.gateway_id
            if (remote or reverse) and (not connection_id or not connection.headers.get(GATEWAY_REGISTRATION_ID_HEADER)
                                       or not selected_instance):
                raise PermissionError("跨端 MCP 缺少已选连接登记或运行实例")
            generation = connection.headers.get("X-Backyard-Backend-Generation", "")
            sender = registry.require_backend_writer(caller_workspace_id, generation)
            await verify_mcp_sender(connection, sender)
        else:
            mcp_peer = auth.peer_gateway_id
            if (remote is not None or not mcp_peer or mcp_peer == registry.gateway_id or not selected_instance
                    or connection.headers.get("X-Backyard-Gateway-Id") != mcp_peer):
                raise PermissionError("受管 MCP 的联邦来源或目标实例不可核实")
            source_gateway = mcp_peer
        if connection.method == "POST":
            try:
                invocation = mcp_request_invocation(await connection.json())
            except (TypeError, ValueError) as error:
                raise ValueError("受管 MCP 请求格式或执行身份无效") from error
            if invocation is not None and (
                invocation.source_gateway_id != source_gateway or invocation.workspace_id != caller_workspace_id
                or invocation.target_gateway_id != gateway_id or invocation.instance_id != selected_instance
                or invocation.service_id != service_id or invocation.request_id != get_request_id(connection)
                or not expected_digest or not connection.headers.get("mcp-session-id")
            ):
                raise PermissionError("受管 MCP 请求身份与原工作区、调用或插件实例不一致")
        if auth.kind == "local" and registry.require_backend_writer(caller_workspace_id, generation) != sender:
            raise PermissionError("受管 MCP 原工作区进程已更换")
        if reverse is not None:
            if expected_digest is not None:
                headers["x-backyard-plugin-package-digest"] = expected_digest
            return _ServiceRoute(httpx.URL(str(connection.url)), headers, asyncio.Event(), selected_instance or "",
                                 gateway_id, True, reverse=reverse)
    if remote is not None:
        if debug_control:
            raise PermissionError("调试运行控制必须由原生 Gateway 转发")
        headers.update(remote.headers)
        if expected_digest is not None:
            headers["X-Backyard-Plugin-Package-Digest"] = expected_digest
        url = build_upstream_url(remote.base_url, (), connection.url.path.lstrip("/"))
        return _ServiceRoute(url.copy_merge_params(tuple(query)), headers, remote.stopped, selected_instance or "", gateway_id, True)
    # 工作区插件与 Backend 路由换代分离；Backend 单独重启不能退役原服务连接。
    native_workspace = workspace_id or (caller_workspace_id if mcp_peer is None else None)
    if native_workspace is not None:
        target = registry.resolve((gateway_id, native_workspace))
        if target.connection_kind != "local":
            raise LookupError("插件服务不属于原生工作区")
    if policy.native_headers is not None:
        headers.update(policy.native_headers(connection, auth))
    owner = connection.app.state.service_plugins
    debug_ready = None
    if observation_id is not None:
        endpoint, allowed_query = owner.observation_endpoint((package_id, plugin_id, workspace_id),
            service_id=service_id, observation_id=observation_id)
        query = [(key, value) for key, value in query if key != "workspace_id"]
        if (any(key not in allowed_query for key, _ in query)
                or any(len(value.encode("utf-8")) > 512 for _, value in query)):
            raise ValueError("插件观察查询超出声明范围")
        headers["X-Backyard-Observation-Actor"] = auth.peer_gateway_id or "local"
    else:
        binding = PluginBinding(package_id=package_id, plugin_id=plugin_id, workspace_id=workspace_id,
                                package_version=package_version, enabled=True)
        if debug_control:
            endpoint, debug_ready = owner.debug_control_endpoint(binding, selected_instance)
        elif policy.resource_stream and workspace_id is not None and selected_instance is None:
            assert isinstance(connection, Request)
            endpoint = await _wait_for_resource_endpoint(connection, owner, binding, service_id)
        else:
            endpoint = owner.service_endpoint(binding, service_id=service_id,
                instance_id=selected_instance, websocket=websocket)
        # 观察和资源变化流随实例退役，只有业务请求持有运行实例。
        if not policy.resource_stream:
            references.callback(await owner.hold_service_request(binding, endpoint.instance_id))
    if expected_digest is not None and expected_digest != endpoint.package_digest:
        raise LookupError("插件制品已变化，请重新核对原授权")
    headers.update({"X-Local-Token": endpoint.token, "X-Request-ID": get_request_id(connection),
                    "X-Backyard-Gateway-Id": gateway_id})
    if workspace_id is not None:
        headers["x-backyard-workspace-id"] = workspace_id
    query = [(key, value) for key, value in query if key not in {"package_version", "workspace_id"}]
    url = httpx.URL(endpoint.url) if debug_control else build_upstream_url(endpoint.url, (), path)
    return _ServiceRoute(url.copy_merge_params(tuple(query)), headers, endpoint.stopped,
        endpoint.instance_id, gateway_id, package_digest=endpoint.package_digest, debug_ready=debug_ready,
        mcp_peer=mcp_peer)


async def _watch_route(stopped: asyncio.Event) -> None:
    await stopped.wait()
    raise LookupError("插件原实例或 Gateway 路由已退役")


def plugin_events_response(
    source: AsyncIterable[bytes | str], *,
    stopped: asyncio.Event, close: Callable[[], None], body: UpstreamResponseBody | None,
) -> ProxyStreamingResponse:
    async def invalidated() -> bytes:
        await stopped.wait()
        return encode_event(REALTIME_ERROR_EVENT, {
            "status": 503, "message": "插件原实例或 Gateway 路由已退役",
        }).encode()

    async def release() -> None:
        try:
            if body is not None:
                await body.aclose()
        finally:
            close()

    return ProxyStreamingResponse(source, media_type=EVENT_MEDIA_TYPE, headers=EVENT_NO_CACHE_HEADERS,
                                  invalidation=invalidated, close=release)


async def _observation_events(body: UpstreamResponseBody, route: _ServiceRoute) -> AsyncIterable[bytes]:
    lines = RealtimeLines(PLUGIN_REALTIME_MAX_LINE_BYTES)
    snapshot_received = False
    try:
        async for chunk in body:
            for line in lines.feed(chunk):
                frame = realtime_frame(line)
                if frame["type"] == "heartbeat":
                    yield line + b"\n"
                    continue
                event = frame["event"]
                if route.remote and event == REALTIME_ERROR_EVENT:
                    yield line + b"\n"
                    return
                if event == "error":
                    detail = frame["data"]
                    if not isinstance(detail, dict) or not isinstance(detail.get("message"), str):
                        raise ValueError("插件观察错误缺少原因")
                    raise ValueError(detail["message"][:4096])
                if not snapshot_received:
                    if event != "snapshot":
                        raise ValueError("插件观察的首个业务事件必须是有界现态")
                    snapshot_received = True
                elif event not in {"changed", "gap"}:
                    raise ValueError("插件观察返回未声明的事件")
                if event == "gap":
                    # 正常缺口交回共享重试预算，重开后从新的首帧继续。
                    return
                yield line + b"\n"
                await asyncio.sleep(0)
        lines.finish()
    except ValueError as error:
        yield encode_event(REALTIME_ERROR_EVENT, {"status": 422, "message": str(error)}).encode()
    except httpx.ReadTimeout:
        yield encode_event(REALTIME_ERROR_EVENT, {"status": 504, "message": "插件观察上游停止交付"}).encode()


def _service_response_headers(response: httpx.Response) -> dict[str, str]:
    return filter_hop_by_hop_headers((key, value) for key, value in response.headers.items()
        if key.lower() not in GATEWAY_PROXY_DROPPED_HEADERS | {
            "set-cookie", "content-length", "content-encoding",
            "x-backyard-plugin-instance-id", "x-backyard-plugin-gateway-id", "x-backyard-plugin-package-digest"})


class _ServiceResponse(StreamingResponse):
    """整个 HTTP 响应随原实例／授权退役，空闲事件流 也能立即结束。"""

    def __init__(self, body: UpstreamResponseBody, *, request: Request,
                 route: _ServiceRoute, response: httpx.Response,
                 observation_stream: bool = False, resource_stream: bool = False) -> None:
        if observation_stream:
            source = _observation_events(body, route)
        elif resource_stream:
            source = forward_realtime_body(body, line_limit=PLUGIN_REALTIME_MAX_LINE_BYTES)
        else:
            source = body
        super().__init__(source, status_code=response.status_code, headers=_service_response_headers(response))
        if route.remote and response.is_success:
            remote_instance = response.headers.get("X-Backyard-Plugin-Instance-Id")
            remote_gateway = response.headers.get("X-Backyard-Plugin-Gateway-Id")
            if (not remote_instance or not remote_gateway or (route.instance_id and remote_instance != route.instance_id)
                or remote_gateway != route.gateway_id):
                raise ValueError("远端插件服务未返回有效的原始实例身份")
            self.headers["X-Backyard-Plugin-Instance-Id"] = remote_instance
            self.headers["X-Backyard-Plugin-Gateway-Id"] = remote_gateway
            if package_digest := response.headers.get("X-Backyard-Plugin-Package-Digest"):
                self.headers["X-Backyard-Plugin-Package-Digest"] = package_digest
        elif not route.remote and route.instance_id:
            self.headers["X-Backyard-Plugin-Instance-Id"] = route.instance_id
            self.headers["X-Backyard-Plugin-Gateway-Id"] = route.gateway_id
            if route.package_digest is not None:
                self.headers["X-Backyard-Plugin-Package-Digest"] = route.package_digest
        self.request, self.route, self.body = request, route, body
        self.bounded_stream = observation_stream or resource_stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started, completed = False, False
        revoked: HTTPException | None = None
        async def write(message: Message) -> None:
            if self.bounded_stream:
                async with asyncio.timeout(REALTIME_STALL_SECONDS):
                    await send(message)
            else:
                await send(message)

        async def forward(message: Message) -> None:
            nonlocal started, completed
            if self.route.stopped.is_set():
                # 由退役监听结清流，退役后的帧不能进入待写窗口。
                await asyncio.Future()
            if self.route.mcp_peer and message.get("body"):
                # 授权撤销后，已产生而尚未交付的控件正文和截图也不得外发。
                if check := getattr(self.request.state, "reverse_desktop_check", None):
                    check()
                else:
                    current = verify_gateway_access(None, self.request.headers.get("X-Backyard-Federation-Token"))
                    if current.peer_gateway_id != self.route.mcp_peer:
                        raise PermissionError("受管 MCP 的原联邦授权已变化")
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                completed = True
            await write(message)

        async def watch() -> None:
            nonlocal revoked
            try:
                await _watch_route(self.route.stopped)
            except LookupError as error:
                revoked = HTTPException(409, str(error))

        try:
            await run_channel(super().__call__(scope, receive, forward), watch())
            if revoked is not None:
                if not started:
                    status = 503 if self.bounded_stream and revoked.status_code == 409 else revoked.status_code
                    await JSONResponse(status_code=status,
                        content={"detail": revoked.detail, "request_id": get_request_id(self.request)})(scope, receive, send)
                elif not completed:
                    # 已发送响应头后，撤权／退役只结束原流，不能再发送另一个 HTTP 错误。
                    error_frame = encode_event(REALTIME_ERROR_EVENT, {
                        "status": 503 if revoked.status_code == 409 else revoked.status_code,
                        "message": str(revoked.detail),
                    }).encode() if self.bounded_stream else b""
                    await write({"type": "http.response.body", "body": error_frame, "more_body": False})
        finally:
            await self.body.aclose()


@router.api_route(BINDING_PATH, methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    response_model=None, include_in_schema=False)
@router.api_route(SERVICE_PATH, methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    response_model=None, include_in_schema=False)
@http_operation("protocol", "dispatch")
async def service_request(package_id: str, plugin_id: str, service_id: str,
    path: str, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    package_version: str | None = None, instance_id: str | None = None,
    workspace_id: CanonicalWorkspaceId | None = None,
) -> Response:
    observation_id = None
    decoded_path = path
    while (decoded := unquote(decoded_path)) != decoded_path:
        decoded_path = decoded
    if decoded_path.lstrip("./").split("/", 1)[0] == "observations":
        match = _OBSERVATION.fullmatch(path)
        if match is None or instance_id is not None or request.method != "GET":
            raise HTTPException(404, "未登记的插件观察入口")
        observation_id = match[1]
        reserved = {"token", "binding", "package_version", "instance_id"}
        keys = {key for key, _ in request.query_params.multi_items()}
        if (keys & reserved or len(keys) > 12 or len(request.url.query.encode()) > 8192
                or request.headers.get("x-backyard-plugin-instance-id") is not None
                or len(request.query_params.multi_items()) != len(keys)
                or request.headers.get("content-length", "0") != "0" or request.headers.get("transfer-encoding")):
            raise HTTPException(422, "插件观察请求参数无效")
    elif package_version is None:
        raise HTTPException(422, "插件服务请求缺少包版本")
    resolve_policy = request.app.state.plugin_service_proxy_policies.get((package_id, plugin_id))
    policy = _DEFAULT_POLICY if resolve_policy is None else resolve_policy(service_id, request.method, path)
    bounded_stream = observation_id is not None or policy.resource_stream
    # 路由引用一直留到响应体完成；不能在返回 StreamingResponse 时提前归还。
    routes = ExitStack()
    body: UpstreamResponseBody | None = None
    handed_off = False

    try:
        try:
            route = await _route(routes, request, auth, package_id=package_id, plugin_id=plugin_id, workspace_id=workspace_id,
                package_version=package_version, instance_id=instance_id, service_id=service_id,
                path=path, observation_id=observation_id, bounded_stream=bounded_stream, policy=policy)
        except PluginObservationUnavailable as error:
            raise HTTPException(error.status_code, str(error)) from error
        except (LookupError, FederationError) as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        if route.stopped.is_set():
            raise HTTPException(503 if observation_id is not None else 409, "插件原路由已退役")
        client = request.app.state.service_plugins.client
        timeout = httpx.Timeout(REALTIME_STALL_SECONDS) if bounded_stream else None
        response: httpx.Response | None = None

        async def open_response() -> None:
            nonlocal response, body
            request.state.proxy_request = True
            if route.reverse is not None:
                response = await route.reverse.desktop.open({
                    "method": request.method, "request_id": get_request_id(request), "headers": route.headers,
                    "package_version": package_version, "registration_id": request.headers[GATEWAY_REGISTRATION_ID_HEADER],
                    "body": (await request.body()).decode(),
                })
            else:
                upstream = client.build_request(request.method, route.url, content=None if bounded_stream else request.stream(),
                    headers=route.headers, timeout=timeout)
                if check := getattr(request.state, "reverse_desktop_check", None):
                    check()
                response = await send_upstream_request(client, upstream)
            body = UpstreamResponseBody(response, routes.close)

        async def open_bounded_stream() -> None:
            nonlocal response
            async with asyncio.timeout(REALTIME_STALL_SECONDS):
                await open_response()
                assert response is not None and body is not None
                if response.is_redirect:
                    raise HTTPException(502, "插件观察不允许上游重定向")
                response = await budgeted_realtime_response(response)
                if response.is_success and response.headers.get("content-type", "").partition(";")[0] != EVENT_MEDIA_TYPE:
                    raise HTTPException(422, "插件观察端点必须返回 NDJSON")

        # 原租约覆盖打开上游和后续流；撤权或退役会取消在途读取。
        await run_channel(open_bounded_stream() if bounded_stream else open_response(),
                          _watch_route(route.stopped))
        assert response is not None and body is not None
        if bounded_stream and not response.is_success:
            return Response(response.content, status_code=response.status_code,
                            headers=_service_response_headers(response))
        result = _ServiceResponse(body, request=request, route=route, response=response,
             observation_stream=observation_id is not None, resource_stream=policy.resource_stream)
        handed_off = True
        return result
    except ExceptionGroup as error:
        _, unhandled = error.split((httpx.RequestError, LookupError))
        if unhandled is not None or error.subgroup(httpx.RequestError) is None:
            raise
        # 断网和实例退役可能在同一轮结清；保留完整异常链并沿原连接失败出口报告。
        logger.exception("插件上游请求失败且原实例退役: request_id=%s instance_id=%s service_id=%s",
            get_request_id(request), instance_id, service_id)
        raise HTTPException(502, f"插件上游连接失败: instance_id={instance_id}, service_id={service_id}, "
            "error_type=ExceptionGroup；请查看 Gateway 服务日志") from error
    except httpx.RequestError as error:
        logger.exception("插件上游请求失败: request_id=%s instance_id=%s service_id=%s",
            get_request_id(request), instance_id, service_id)
        raise HTTPException(502, f"插件上游连接失败: instance_id={instance_id}, service_id={service_id}, "
            f"error_type={type(error).__name__}；请查看 Gateway 服务日志") from error
    except TimeoutError as error:
        raise HTTPException(504, f"插件上游响应头超时: instance_id={instance_id}, service_id={service_id}") from error
    except LookupError as error:
        raise HTTPException(503 if observation_id is not None else 409, str(error)) from error
    finally:
        if not handed_off:
            if body is not None:
                await body.aclose()
            else:
                routes.close()


@router.websocket(SERVICE_PATH)
async def service_websocket(websocket: WebSocket, package_id: str, plugin_id: str, instance_id: str,
    service_id: str, path: str, package_version: str, workspace_id: CanonicalWorkspaceId | None = None,
) -> None:
    try:
        auth = verify_gateway_access(
            x_local_token=websocket.headers.get("x-local-token") or websocket.query_params.get("token"),
            x_backyard_federation_token=websocket.headers.get("x-backyard-federation-token"))
        with ExitStack() as routes:
            route = await _route(routes, websocket, auth, package_id=package_id, plugin_id=plugin_id, workspace_id=workspace_id,
                    package_version=package_version, instance_id=instance_id, service_id=service_id,
                    path=path, websocket=True)
            if route.stopped.is_set():
                raise LookupError("插件原路由已退役")
            url = str(route.url.copy_with(scheme="wss" if route.url.scheme == "https" else "ws"))

            async def relay() -> None:
                async with connect(url, additional_headers=route.headers, compression=None, proxy=None,
                    max_queue=1, write_limit=256 * 1024, open_timeout=10, close_timeout=5) as upstream:
                    await websocket.accept()
                    await run_channel(relay_websocket_client_to_upstream(websocket, upstream),
                        relay_websocket_upstream_to_client(websocket, upstream))

            await run_channel(relay(), _watch_route(route.stopped))
    except PermissionError as error:
        await websocket.send_denial_response(JSONResponse(status_code=403,
            content={"detail": str(error), "request_id": get_request_id(websocket)}))
    except HTTPException as error:
        if websocket.application_state == WebSocketState.CONNECTING:
            await websocket.send_denial_response(JSONResponse(status_code=error.status_code,
                content={"detail": error.detail, "request_id": get_request_id(websocket)}))
        else:
            await close_channel(websocket, code=1008, reason="service_access_revoked")
    except (LookupError, ValueError) as error:
        logger.info("插件原连接失效: request_id=%s error=%s", get_request_id(websocket), error)
        if websocket.application_state == WebSocketState.CONNECTING:
            await websocket.send_denial_response(JSONResponse(status_code=409,
                content={"detail": str(error), "request_id": get_request_id(websocket)}))
        else:
            await close_channel(websocket, code=1008, reason="service_instance_retired")
    except (ConnectionClosed, WebSocketDisconnect):
        await close_channel(websocket)
    except InvalidStatus as error:
        # 原生目标的准入拒绝仍归原请求，Relay 不将它伪报为内部服务故障。
        await websocket.send_denial_response(Response(bytes(error.response.body), status_code=error.response.status_code,
            headers=filter_hop_by_hop_headers((key, value) for key, value in error.response.headers.raw_items()
                if key.lower() not in GATEWAY_PROXY_DROPPED_HEADERS | {"set-cookie"})))
    except Exception:
        logger.exception("插件 WebSocket 连接失败: request_id=%s instance_id=%s service_id=%s",
            get_request_id(websocket), instance_id, service_id)
        await close_channel(websocket, code=1011, reason="service_upstream_failed")


@router.websocket(BINDING_DEBUG_RUNTIME_PATH)
@router.websocket(INSTANCE_DEBUG_RUNTIME_PATH)
async def debug_runtime_websocket(
    websocket: WebSocket,
    package_id: str,
    plugin_id: str,
    package_version: str,
    instance_id: str | None = None,
    workspace_id: CanonicalWorkspaceId | None = None,
) -> None:
    """Backend 内部的调试运行控制通道；不占用普通 DAP 业务服务路由。"""
    try:
        if websocket.query_params.get("token") is not None:
            raise PermissionError("调试运行控制不接受查询参数凭据")
        header_workspace = websocket.headers.get("x-backyard-workspace-id")
        if header_workspace and workspace_id and header_workspace != workspace_id:
            raise ValueError("调试运行通道的 Workspace 头与查询参数冲突")
        workspace_id = workspace_id or header_workspace
        if not workspace_id:
            raise ValueError("调试运行通道必须明确指定 workspace_id")
        auth = verify_gateway_access(
            x_local_token=websocket.headers.get("x-local-token"),
            x_backyard_federation_token=websocket.headers.get("x-backyard-federation-token"),
        )
        if auth.kind != "local":
            raise PermissionError("调试运行控制只接受本机 Workspace Backend")
        with ExitStack() as routes:
            route = await _route(routes, websocket, auth, package_id=package_id, plugin_id=plugin_id,
                workspace_id=workspace_id, package_version=package_version, instance_id=instance_id,
                service_id="dap", path="", websocket=True, debug_control=True)
            if route.stopped.is_set():
                raise LookupError("插件原路由已退役")
            assert route.debug_ready is not None
            url = str(route.url.copy_with(scheme="wss" if route.url.scheme == "https" else "ws"))

            async def relay_debug_runtime() -> None:
                async with connect(
                    url, additional_headers=route.headers, compression=None, max_queue=1, proxy=None,
                    write_limit=256 * 1024, open_timeout=10, close_timeout=5,
                ) as upstream:
                    await websocket.accept()
                    await websocket.send_json(route.debug_ready)
                    await run_channel(
                        relay_websocket_client_to_upstream(websocket, upstream),
                        relay_websocket_upstream_to_client(websocket, upstream),
                    )

            await run_channel(relay_debug_runtime(), _watch_route(route.stopped))
    except PermissionError as error:
        await websocket.send_denial_response(JSONResponse(status_code=403,
            content={"detail": str(error), "request_id": get_request_id(websocket)}))
    except HTTPException as error:
        if websocket.application_state == WebSocketState.CONNECTING:
            await websocket.send_denial_response(JSONResponse(status_code=error.status_code,
                content={"detail": error.detail, "request_id": get_request_id(websocket)}))
        else:
            await close_channel(websocket, code=1008, reason="service_access_revoked")
    except (LookupError, ValueError) as error:
        logger.info("插件调试运行通道不可用: request_id=%s error=%s", get_request_id(websocket), error)
        if websocket.application_state == WebSocketState.CONNECTING:
            await websocket.send_denial_response(JSONResponse(status_code=409,
                content={"detail": str(error), "request_id": get_request_id(websocket)}))
        else:
            await close_channel(websocket, code=1008, reason="service_instance_retired")
    except (ConnectionClosed, WebSocketDisconnect):
        await close_channel(websocket)
    except InvalidStatus as error:
        await websocket.send_denial_response(Response(bytes(error.response.body), status_code=error.response.status_code,
            headers=filter_hop_by_hop_headers((key, value) for key, value in error.response.headers.raw_items()
                if key.lower() not in GATEWAY_PROXY_DROPPED_HEADERS | {"set-cookie"})))
    except Exception:
        logger.exception("插件调试运行通道连接失败: request_id=%s instance_id=%s",
            get_request_id(websocket), instance_id)
        await close_channel(websocket, code=1011, reason="debug_runtime_upstream_failed")
