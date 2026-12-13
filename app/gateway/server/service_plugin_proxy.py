"""具名服务 HTTP／流路由；只选择原实例，不启动代码或重放请求。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated
from urllib.parse import unquote

import httpx
from boxteam_plugin_sdk.http import get_request_id, verify_local_control_request
from fastapi import (
    APIRouter,
    Depends,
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
    federation_capability_allowed,
    require_federation_capability,
    verify_gateway_access,
)
from app.gateway.federation.policy import (
    Capability,
    FederationPolicyStore,
)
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
from app.gateway.server.management_routes import management_gateway_route
from app.protocol.event_stream import (
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
)
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.realtime import (
    PLUGIN_REALTIME_MAX_LINE_BYTES,
    REALTIME_STALL_SECONDS,
    REALTIME_TERMINAL_EVENT,
    RealtimeLines,
    realtime_frame,
)
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.service_plugin import PluginBinding, PluginTarget

router = APIRouter()
logger = logging.getLogger(__name__)
BINDING_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/services/{service_id}/{path:path}"
SERVICE_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/instances/{instance_id}/services/{service_id}/{path:path}"
BINDING_DEBUG_RUNTIME_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/debug-runtime"
INSTANCE_DEBUG_RUNTIME_PATH = "/api/gateway/service-plugins/{package_id}/{plugin_id}/instances/{instance_id}/debug-runtime"
_workspace_id_adapter = TypeAdapter(CanonicalWorkspaceId)
_OBSERVATION = re.compile(r"observations/([a-z][a-z0-9_-]{0,63})/events")


@dataclass(frozen=True, slots=True)
class _ServiceRoute:
    url: httpx.URL
    headers: dict[str, str]
    stopped: asyncio.Event
    instance_id: str
    gateway_id: str
    remote: bool = False
    package_digest: str | None = field(default=None, kw_only=True)


@contextmanager
def plugin_gateway_route(request: Request, payload: PluginTarget,
                   auth: GatewayAuthContext) -> Iterator[_ServiceRoute | None]:
    with management_gateway_route(request, gateway_id=payload.gateway_id,
        gateway_connection_id=payload.gateway_connection_id, auth=auth) as remote:
        if remote is not None:
            yield _ServiceRoute(httpx.URL(remote.base_url + request.url.path), remote.headers,
                remote.stopped, "", payload.gateway_id, True)
            return
        yield None


@contextmanager
def _route(connection: HTTPConnection, auth: GatewayAuthContext, *, package_id: str,
           plugin_id: str, workspace_id: str | None, package_version: str | None,
           instance_id: str | None, service_id: str, path: str, websocket: bool = False,
           observation_id: str | None = None, bounded_stream: bool = False) -> Iterator[_ServiceRoute]:
    registry = connection.app.state.registry
    header_gateway = parse_target_gateway_id(connection.headers.get(TARGET_GATEWAY_ID_HEADER))
    query_gateway = parse_target_gateway_id(connection.query_params.get("target_gateway_id"))
    if header_gateway and query_gateway and header_gateway != query_gateway:
        raise ValueError("插件服务目标 Gateway 头部与查询冲突")
    gateway_id = header_gateway or query_gateway or registry.gateway_id
    header_connection = connection.headers.get("X-BoxTeam-Gateway-Connection-Id")
    query_connection = connection.query_params.get("gateway_connection_id") if websocket else None
    if header_connection is not None and query_connection is not None and header_connection != query_connection:
        raise ValueError("插件服务 Gateway 连接头部与查询冲突")
    connection_id = header_connection if header_connection is not None else query_connection
    if (connection_id is not None and workspace_id is not None and gateway_id != registry.gateway_id
            and package_id == "boxteam.developer-tools" and plugin_id in {"terminal", "browser"}):
        registry.remote_connection_for_target(registry.resolve((gateway_id, workspace_id)), connection_id=connection_id)
    routing_params = {"token", "target_gateway_id"}
    if websocket:
        routing_params.add("gateway_connection_id")
    with management_gateway_route(connection, gateway_id=gateway_id, gateway_connection_id=connection_id, auth=auth) as remote:
        query = [(key, value) for key, value in connection.query_params.multi_items() if key not in routing_params]
        headers = {key: value for key, value in connection.headers.items()
                   if key.lower() in {"content-type", "content-encoding", "accept", "last-event-id", "mcp-session-id", "mcp-protocol-version", "x-boxteam-plugin-instance-id", "x-boxteam-workspace-id"}}
        if bounded_stream:
            headers["Accept-Encoding"] = "identity"
        caller_workspace_id = connection.headers.get("X-BoxTeam-Workspace-Id")
        if caller_workspace_id is not None:
            _workspace_id_adapter.validate_python(caller_workspace_id)
            if (workspace_id is not None or observation_id is not None) and caller_workspace_id != workspace_id:
                raise ValueError("插件实例与请求工作区不一致")
        header_instance = connection.headers.get("X-BoxTeam-Plugin-Instance-Id")
        if instance_id is not None and header_instance is not None and instance_id != header_instance:
            raise ValueError("插件实例路径与请求头身份冲突")
        selected_instance = instance_id or header_instance
        if remote is not None:
            headers.update(remote.headers)
            url = build_upstream_url(remote.base_url, (), connection.url.path.lstrip("/"))
            yield _ServiceRoute(url.copy_merge_params(tuple(query)), headers, remote.stopped, selected_instance or "", gateway_id, True)
            return
        # 工作区插件与 Backend 路由换代分离；Backend 单独重启不能退役原服务连接。
        native_workspace = workspace_id or caller_workspace_id
        if native_workspace is not None:
            target = registry.resolve((gateway_id, native_workspace))
            if target.connection_kind != "local":
                raise LookupError("插件服务不属于原生工作区")
        owner = connection.app.state.service_plugins
        slot = owner.slots.get((package_id, plugin_id, workspace_id))
        if observation_id is not None:
            if slot is None or not slot.binding.enabled:
                raise HTTPException(404, "插件观察未找到当前启用的安装绑定")
            if slot.state in {"stopped", "stopping", "waiting", "starting"}:
                raise HTTPException(503, "插件观察的运行实例尚未就绪")
            if slot.declaration is None:
                raise HTTPException(409, "插件观察的安装声明不可用")
            declaration = next((item for service in slot.declaration.contributes.services if service.service_id == service_id
                                for item in service.observations if item.id == observation_id), None)
            if declaration is None:
                raise HTTPException(404, "插件服务未声明该观察入口")
            query = [(key, value) for key, value in query if key != "workspace_id"]
            if (any(key not in declaration.query for key, _ in query)
                    or any(len(value.encode("utf-8")) > 512 for _, value in query)):
                raise ValueError("插件观察查询超出声明范围")
            headers["X-BoxTeam-Observation-Actor"] = auth.peer_gateway_id or "local"
            binding = slot.binding
        else:
            binding = PluginBinding(package_id=package_id, plugin_id=plugin_id, workspace_id=workspace_id,
                                    package_version=package_version, enabled=True)
        if selected_instance is None:
            if slot is None or slot.receipt is None:
                raise LookupError("插件绑定尚无可用实例")
            selected_instance = slot.receipt.instance_id
        base_url, token, stopped, package_digest = owner.service(binding, service_id=service_id,
            instance_id=selected_instance, websocket=websocket)
        headers.update({"X-Local-Token": token, "X-Request-ID": get_request_id(connection),
                        "X-BoxTeam-Gateway-Id": gateway_id})
        if binding.workspace_id is not None:
            headers["x-boxteam-workspace-id"] = binding.workspace_id
        if binding.package_id == "boxteam.developer-tools" and binding.plugin_id == "terminal" and not websocket:
            # PTY 管理只接受原生 Backend owner 通道；浏览器只持一次性 WS grant。
            if auth.kind != "local" or not isinstance(connection, Request):
                raise PermissionError("Terminal 管理必须经过原工作区资源 owner")
            verify_local_control_request(connection)
            if connection.headers.get("X-BoxTeam-Resource-Owner") != "workspace-terminal":
                raise PermissionError("Terminal 管理缺少工作区资源 owner 身份")
            headers["X-BoxTeam-Resource-Owner"] = "workspace-terminal"
        if binding.package_id == "boxteam.developer-tools" and binding.plugin_id == "browser" and not websocket:
            artifact_read = isinstance(connection, Request) and connection.method == "GET" and re.fullmatch(
                r"api/browsers/[^/]+/(?:downloads|screenshots)/[^/]+", path,
            ) is not None
            if not artifact_read:
                if auth.kind != "local" or not isinstance(connection, Request):
                    raise PermissionError("Browser 管理必须经过原工作区资源 owner")
                verify_local_control_request(connection)
                if connection.headers.get("X-BoxTeam-Resource-Owner") != "workspace-browser":
                    raise PermissionError("Browser 管理缺少工作区资源 owner 身份")
                headers["X-BoxTeam-Resource-Owner"] = "workspace-browser"
                actor = connection.headers.get("X-BoxTeam-Actor")
                if actor is not None:
                    if actor not in {"agent", "user:http"}:
                        raise PermissionError("Browser 操作 actor 无效")
                    headers["X-BoxTeam-Actor"] = actor
                if actor == "agent" and (source := connection.headers.get("X-BoxTeam-Browser-Activity")):
                    headers["X-BoxTeam-Browser-Activity"] = source
        query = [(key, value) for key, value in query if key not in {"package_version", "workspace_id"}]
        yield _ServiceRoute(build_upstream_url(base_url, (), path).copy_merge_params(tuple(query)), headers, stopped,
            selected_instance, gateway_id, package_digest=package_digest)


async def _watch_access(connection: HTTPConnection, auth: GatewayAuthContext, stopped: asyncio.Event,
                        capabilities: tuple[Capability, ...] = ("send", "read")) -> None:
    """每次策略发布核准入；帧转发只传字节，不新增逐帧网络检查。"""
    async def retired() -> None:
        await stopped.wait()

    async def policy() -> None:
        store: FederationPolicyStore = connection.app.state.federation_policy_store
        while True:
            changed = store.changed
            for capability in capabilities:
                require_federation_capability(connection, auth, capability)
            await changed.wait()

    if auth.kind == "local":
        await retired()
    else:
        await run_channel(retired(), policy())
    raise LookupError("插件原实例或 Gateway 路由已退役")


def plugin_events_response(
    source: AsyncIterable[bytes | str], *, request: Request, auth: GatewayAuthContext,
    stopped: asyncio.Event, close: Callable[[], None], body: UpstreamResponseBody | None,
    capabilities: tuple[Capability, ...],
) -> ProxyStreamingResponse:
    async def invalidated() -> bytes:
        try:
            await _watch_access(request, auth, stopped, capabilities)
        except LookupError as error:
            data = {"status": 503, "message": str(error)}
        except HTTPException as error:
            data = {"status": error.status_code, "message": str(error.detail)}
        return encode_event(REALTIME_TERMINAL_EVENT, data).encode()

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
                if route.remote and event == REALTIME_TERMINAL_EVENT:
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
        yield encode_event(REALTIME_TERMINAL_EVENT, {"status": 422, "message": str(error)}).encode()
    except httpx.ReadTimeout:
        yield encode_event(REALTIME_TERMINAL_EVENT, {"status": 504, "message": "插件观察上游停止交付"}).encode()


def _service_response_headers(response: httpx.Response) -> dict[str, str]:
    return filter_hop_by_hop_headers((key, value) for key, value in response.headers.items()
        if key.lower() not in GATEWAY_PROXY_DROPPED_HEADERS | {
            "set-cookie", "content-length", "content-encoding",
            "x-boxteam-plugin-instance-id", "x-boxteam-plugin-gateway-id", "x-boxteam-plugin-package-digest"})


class _ServiceResponse(StreamingResponse):
    """整个 HTTP 响应随原实例／授权退役，空闲事件流 也能立即结束。"""

    def __init__(self, body: UpstreamResponseBody, *, request: Request, auth: GatewayAuthContext,
                 route: _ServiceRoute, response: httpx.Response,
                 capabilities: tuple[Capability, ...] = ("send", "read"),
                 observation_stream: bool = False, resource_stream: bool = False) -> None:
        if observation_stream:
            source = _observation_events(body, route)
        elif resource_stream:
            source = forward_realtime_body(body, line_limit=PLUGIN_REALTIME_MAX_LINE_BYTES)
        else:
            source = body
        super().__init__(source, status_code=response.status_code, headers=_service_response_headers(response))
        if route.remote and response.is_success:
            remote_instance = response.headers.get("X-BoxTeam-Plugin-Instance-Id")
            remote_gateway = response.headers.get("X-BoxTeam-Plugin-Gateway-Id")
            if (not remote_instance or not remote_gateway or (route.instance_id and remote_instance != route.instance_id)
                or remote_gateway != route.gateway_id):
                raise ValueError("远端插件服务未返回有效的原始实例身份")
            self.headers["X-BoxTeam-Plugin-Instance-Id"] = remote_instance
            self.headers["X-BoxTeam-Plugin-Gateway-Id"] = remote_gateway
            if package_digest := response.headers.get("X-BoxTeam-Plugin-Package-Digest"):
                self.headers["X-BoxTeam-Plugin-Package-Digest"] = package_digest
        elif not route.remote and route.instance_id:
            self.headers["X-BoxTeam-Plugin-Instance-Id"] = route.instance_id
            self.headers["X-BoxTeam-Plugin-Gateway-Id"] = route.gateway_id
            if route.package_digest is not None:
                self.headers["X-BoxTeam-Plugin-Package-Digest"] = route.package_digest
        self.request, self.auth, self.route, self.body = request, auth, route, body
        self.capabilities = capabilities
        self.bounded_stream = observation_stream or resource_stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started, completed = False, False
        revoked: HTTPException | None = None
        policy: FederationPolicyStore | None = (
            self.request.app.state.federation_policy_store
            if self.bounded_stream and self.auth.kind == "federation" else None
        )
        policy_changed: asyncio.Event | None = None

        async def write(message: Message) -> None:
            if self.bounded_stream:
                async with asyncio.timeout(REALTIME_STALL_SECONDS):
                    await send(message)
            else:
                await send(message)

        async def forward(message: Message) -> None:
            nonlocal started, completed, policy_changed
            if self.bounded_stream:
                # 策略和新数据可能同轮就绪。由原监听结清流，退役帧不得进入待写窗口。
                if self.route.stopped.is_set():
                    await asyncio.Future()
                if policy is not None and policy_changed is not policy.changed:
                    if any(not federation_capability_allowed(self.request, self.auth, capability)
                           for capability in self.capabilities):
                        await asyncio.Future()
                    policy_changed = policy.changed
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                completed = True
            await write(message)

        async def watch() -> None:
            nonlocal revoked
            try:
                await _watch_access(self.request, self.auth, self.route.stopped, self.capabilities)
            except LookupError as error:
                revoked = HTTPException(409, str(error))
            except HTTPException as error:
                revoked = error

        try:
            await run_channel(super().__call__(scope, receive, forward), watch())
            if revoked is not None:
                if not started:
                    status = 503 if self.bounded_stream and revoked.status_code == 409 else revoked.status_code
                    await JSONResponse(status_code=status,
                        content={"detail": revoked.detail, "request_id": get_request_id(self.request)})(scope, receive, send)
                elif not completed:
                    # 已发送响应头后，撤权／退役只结束原流，不能再发送另一个 HTTP 错误。
                    terminal = encode_event(REALTIME_TERMINAL_EVENT, {
                        "status": 503 if revoked.status_code == 409 else revoked.status_code,
                        "message": str(revoked.detail),
                    }).encode() if self.bounded_stream else b""
                    await write({"type": "http.response.body", "body": terminal, "more_body": False})
        finally:
            await self.body.aclose()


@router.api_route(BINDING_PATH, methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    response_model=None, include_in_schema=False)
@router.api_route(SERVICE_PATH, methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    response_model=None, include_in_schema=False)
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
                or request.headers.get("x-boxteam-plugin-instance-id") is not None
                or len(request.query_params.multi_items()) != len(keys)
                or request.headers.get("content-length", "0") != "0" or request.headers.get("transfer-encoding")):
            raise HTTPException(422, "插件观察请求参数无效")
    elif package_version is None:
        raise HTTPException(422, "插件服务请求缺少包版本")
    artifact_read = (package_id == "boxteam.developer-tools" and plugin_id == "browser"
        and request.method == "GET" and re.fullmatch(
            r"api/browsers/[^/]+/(?:downloads|screenshots)/[^/]+", path,
        ) is not None)
    resource_stream = (
        package_id == "boxteam.developer-tools" and service_id == "http" and request.method == "GET"
        and (plugin_id, path) in {("terminal", "api/terminals/events"), ("browser", "api/browsers/events")}
    )
    bounded_stream = observation_id is not None or resource_stream
    capabilities: tuple[Capability, ...] = ("read",) if artifact_read or observation_id is not None else ("send", "read")
    for capability in capabilities:
        require_federation_capability(request, auth, capability)
    # 路由引用一直留到响应体完成；不能在返回 StreamingResponse 时提前归还。
    routes = _route(request, auth, package_id=package_id, plugin_id=plugin_id, workspace_id=workspace_id,
                    package_version=package_version, instance_id=instance_id, service_id=service_id,
                    path=path, observation_id=observation_id, bounded_stream=bounded_stream)
    try:
        route = routes.__enter__()
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    body: UpstreamResponseBody | None = None
    handed_off = False
    def release_route() -> None:
        routes.__exit__(None, None, None)

    try:
        if route.stopped.is_set():
            raise HTTPException(503 if observation_id is not None else 409, "插件原路由已退役")
        client = request.app.state.service_plugins.client
        timeout = httpx.Timeout(REALTIME_STALL_SECONDS) if bounded_stream else None
        upstream = client.build_request(request.method, route.url, content=None if bounded_stream else request.stream(),
            headers=route.headers, timeout=timeout)
        response: httpx.Response | None = None

        async def open_response() -> None:
            nonlocal response, body
            request.state.proxy_request = True
            response = await send_upstream_request(client, upstream)
            body = UpstreamResponseBody(response, release_route)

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
                          _watch_access(request, auth, route.stopped, capabilities))
        assert response is not None and body is not None
        for capability in capabilities:
            require_federation_capability(request, auth, capability)
        if bounded_stream and not response.is_success:
            return Response(response.content, status_code=response.status_code,
                            headers=_service_response_headers(response))
        result = _ServiceResponse(body, request=request, auth=auth, route=route, response=response,
            capabilities=capabilities, observation_stream=observation_id is not None, resource_stream=resource_stream)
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
                routes.__exit__(None, None, None)


@router.websocket(SERVICE_PATH)
async def service_websocket(websocket: WebSocket, package_id: str, plugin_id: str, instance_id: str,
    service_id: str, path: str, package_version: str, workspace_id: CanonicalWorkspaceId | None = None,
) -> None:
    try:
        auth = verify_gateway_access(
            x_local_token=websocket.headers.get("x-local-token") or websocket.query_params.get("token"),
            x_boxteam_federation_token=websocket.headers.get("x-boxteam-federation-token"))
        require_federation_capability(websocket, auth, "send")
        require_federation_capability(websocket, auth, "read")
        with _route(websocket, auth, package_id=package_id, plugin_id=plugin_id, workspace_id=workspace_id,
                    package_version=package_version, instance_id=instance_id, service_id=service_id,
                    path=path, websocket=True) as route:
            if route.stopped.is_set():
                raise LookupError("插件原路由已退役")
            url = str(route.url.copy_with(scheme="wss" if route.url.scheme == "https" else "ws"))

            async def relay() -> None:
                async with connect(url, additional_headers=route.headers, compression=None, proxy=None,
                    max_queue=1, write_limit=256 * 1024, open_timeout=10, close_timeout=5) as upstream:
                    await websocket.accept()
                    await run_channel(relay_websocket_client_to_upstream(websocket, upstream),
                        relay_websocket_upstream_to_client(websocket, upstream))

            await run_channel(relay(), _watch_access(websocket, auth, route.stopped))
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
        header_workspace = websocket.headers.get("x-boxteam-workspace-id")
        if header_workspace and workspace_id and header_workspace != workspace_id:
            raise ValueError("调试运行通道的 Workspace 头与查询参数冲突")
        workspace_id = workspace_id or header_workspace
        if not workspace_id:
            raise ValueError("调试运行通道必须明确指定 workspace_id")
        auth = verify_gateway_access(
            x_local_token=websocket.headers.get("x-local-token"),
            x_boxteam_federation_token=websocket.headers.get("x-boxteam-federation-token"),
        )
        if auth.kind != "local":
            raise PermissionError("调试运行控制只接受本机 Workspace Backend")
        require_federation_capability(websocket, auth, "send")
        require_federation_capability(websocket, auth, "read")
        binding = PluginBinding(
            package_id=package_id, plugin_id=plugin_id, package_version=package_version,
            enabled=True, workspace_id=workspace_id,
        )
        with _route(
            websocket, auth, package_id=package_id, plugin_id=plugin_id, workspace_id=workspace_id,
            package_version=package_version, instance_id=instance_id, service_id="dap",
            path="__debug_runtime__", websocket=True,
        ) as route:
            owner = websocket.app.state.service_plugins
            slot = owner.slots.get(owner.key(binding))
            if slot is None or slot.declaration is None or not any(
                contribution.service_id == "dap" for contribution in slot.declaration.contributes.debuggers
            ):
                raise LookupError("插件未声明可用的 DAP 调试器服务")
            if route.remote:
                raise PermissionError("调试运行控制必须由原生 Gateway 转发")
            if route.stopped.is_set():
                raise LookupError("插件原路由已退役")
            # _route 精确选择、校验并持有原 DAP service 实例；控制通道映射到该实例的具名内部端点。
            service_suffix = "/services/dap/__debug_runtime__"
            if not route.url.path.endswith(service_suffix):
                raise LookupError("插件 DAP service 路径与调试运行通道不符")
            path = route.url.path[:-len(service_suffix)] + "/debug-runtime"
            url = str(route.url.copy_with(path=path, scheme="wss" if route.url.scheme == "https" else "ws"))
            package = owner.packages.get(binding.package_id, binding.package_version)
            ready = {
                "version": 1, "type": "ready", "gateway_id": route.gateway_id,
                "workspace_id": workspace_id, "package_id": binding.package_id,
                "plugin_id": binding.plugin_id, "package_version": binding.package_version,
                "package_digest": package.digest,
                "extension_contract_version": package.manifest.extension_contract_version,
                "declaration_revision": slot.revision,
                "instance_id": route.instance_id, "service_id": "dap", "contract_version": 1,
                "debuggers": [
                    debugger.model_dump(mode="json")
                    for debugger in slot.declaration.contributes.debuggers
                ],
            }

            async def relay_debug_runtime() -> None:
                async with connect(
                    url, additional_headers=route.headers, compression=None, max_queue=1, proxy=None,
                    write_limit=256 * 1024, open_timeout=10, close_timeout=5,
                ) as upstream:
                    await websocket.accept()
                    await websocket.send_json(ready)
                    await run_channel(
                        relay_websocket_client_to_upstream(websocket, upstream),
                        relay_websocket_upstream_to_client(websocket, upstream),
                    )

            await run_channel(relay_debug_runtime(), _watch_access(websocket, auth, route.stopped))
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
