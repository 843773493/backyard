from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from functools import partial
from typing import Annotated
from urllib.parse import unquote

import httpx
from backyard_plugin_sdk.http import get_request_id
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from cachetools import TTLCache
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketState
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.core.async_channel import close_channel, run_channel
from app.core.resource_uri import ResourceUriGrammarError, parse_resource_uri
from app.domain.itemized.derived_execution import COMPOSER_PREDICTION_BODY_BYTES
from app.gateway.auth import (
    LOCAL_TOKEN,
    GatewayAuthContext,
    federation_capability_allowed,
    require_federation_capability,
    verify_gateway_access,
    verify_gateway_download_access,
    verify_gateway_token,
)
from app.gateway.federation.messages import FEDERATION_DEADLINE_SECONDS
from app.gateway.federation.policy import FederationPolicyStore
from app.gateway.protocol.proxy import (
    is_proxied_event_stream_path,
    is_realtime_subscription_path,
    proxy_target_to_proto,
)
from app.gateway.proxy_upstream import (
    GATEWAY_PROXY_DROPPED_HEADERS,
    UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
    ProxyStreamingResponse,
    UpstreamResponseBody,
    budgeted_realtime_response,
    build_upstream_url,
    close_upstream_response,
    filter_hop_by_hop_headers,
    load_proxy_gateway_id,
    parse_target_gateway_id,
    relay_websocket_client_to_upstream,
    relay_websocket_upstream_to_client,
    send_upstream_request,
)
from app.gateway.registry import (
    WorkspaceRouteLease,
    WorkspaceSelector,
    WorkspaceTarget,
)
from app.gateway.registry.owners import workspace_owner
from app.gateway.registry.routes import WorkspaceQueryRoute
from app.gateway.routes._shared import get_registry
from app.gateway.server.developer_tools_proxy_policy import (
    workspace_browser_capabilities,
)
from app.gateway.server.file_transfer_proxy import (
    RECEIVER_HEADERS,
    file_transfer_policy,
)
from app.gateway.server.file_transfer_proxy import router as file_transfer_router
from app.protocol.event_stream import EVENT_MEDIA_TYPE, encode_event
from app.protocol.federation import FederationError
from app.protocol.gateway_http import (
    MEMORY_ACTOR_HEADER,
    NAVIGATION_ACTOR_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.protocol.realtime import (
    REALTIME_ERROR_EVENT,
    REALTIME_STALL_SECONDS,
    RealtimeLines,
    realtime_frame,
)
from app.protocol.request_lifetime import cancel_on_client_disconnect
from app.schemas.canonical_params import (
    CanonicalSessionId,
    CanonicalThreadId,
    CanonicalWorkspaceId,
)
from app.schemas.gateway.federation_targets import ContextGrantTarget
from app.schemas.internal_v2.agent_memory import MemoryTarget
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.communication import ContextQueryRequest
from app.schemas.internal_v2.session_context import (
    SessionContextReadRequest,
    SessionContextSearchRequest,
)
from app.schemas.internal_v2.sse import SseErrorDTO
from app.schemas.internal_v2.workspace import WorkspaceFileScope
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    parse_session_context_ref,
)

router = APIRouter()
logger = logging.getLogger(__name__)

# 工作区 API 代理在逐跳头部之外还要剥离浏览器 Cookie；Gateway 凭据
# 与目标选择头部共用代理的同一份集合。
PROXY_ONLY_DROPPED_HEADERS = GATEWAY_PROXY_DROPPED_HEADERS | {
    "x-backyard-service-plugin-runtime-manage",
    "x-backyard-backend-workspace-id",
    "x-backyard-communication-origin",
    MEMORY_ACTOR_HEADER.lower(),
    "cookie",
    *RECEIVER_HEADERS,
}
WORKSPACE_RUNTIME_READY_WAIT_SECONDS = 120.0
DOWNLOAD_PATH = "workspace/files/download"
BROWSER_CAPTURE_DOWNLOAD = "resources/browser-captures/download"


@dataclass(frozen=True, slots=True)
class NativeDownloadBinding:
    target: tuple[str, str]
    endpoint: str
    query: tuple[tuple[str, str], ...]
    gateway_connection_id: str | None


def native_download_bindings() -> TTLCache[str, NativeDownloadBinding]:
    return TTLCache(maxsize=2048, ttl=600)


def _http_client(request: Request, *, streaming: bool = False) -> httpx.AsyncClient:
    client = getattr(request.app.state, "http_client", None)
    if streaming:
        client = getattr(request.app.state, "streaming_http_client", None)
    if not isinstance(client, httpx.AsyncClient):
        client_name = "streaming_http_client" if streaming else "http_client"
        raise RuntimeError(f"Gateway {client_name} 尚未初始化")  # noqa: TRY004 - 运行时装配错误，保留既有异常类型。
    return client


def _is_streaming_workspace_path(path: str) -> bool:
    """判断工作区 API 是否会返回常驻事件或有限请求流。"""
    path = "/api/v1/" + path.lstrip("/")
    return any(is_proxied_event_stream_path(method, path) for method in ("GET", "POST"))


def _workspace_path_segments(path: str) -> list[str]:
    """两种 mount 共用实际路径分类，编码不能绕过管理权限边界。"""
    decoded = unquote(path)
    while decoded != path:
        path, decoded = decoded, unquote(decoded)
    segments = [segment for segment in decoded.split("/") if segment and segment != "."]
    if len(segments) >= 3 and segments[0] == "workspaces":
        segments = segments[2:]
    return segments


def _navigation_actor(auth: GatewayAuthContext | None) -> str | None:
    """导航幂等主体直接来自本跳验证的 Gateway 凭据。"""
    if auth is None:
        return None
    if auth.kind == "federation":
        return f"federation:{auth.peer_gateway_id}"
    return "local"


def _proxy_headers(
    request: HTTPConnection,
    target: WorkspaceTarget | None = None,
    *,
    gateway_id: str,
    include_credentials: bool = True,
    navigation_actor: str | None = None,
    gateway_connection_id: str | None = None,
) -> dict[str, str]:
    headers = filter_hop_by_hop_headers(
        (key, value)
        for key, value in request.headers.items()
        if key.lower() not in PROXY_ONLY_DROPPED_HEADERS
    )
    headers["X-Request-ID"] = get_request_id(request)
    # 按请求注入 Gateway 自身稳定身份；客户端同名头部已在上面的剥离集合里剔除，
    # 故这里写入的永远是本机 Gateway 的权威 gateway_id。
    headers["X-Backyard-Gateway-Id"] = gateway_id
    if navigation_actor is not None:
        headers[NAVIGATION_ACTOR_HEADER] = navigation_actor
    if target is not None:
        headers["X-Backyard-Workspace-Id"] = target.workspace_id
        if target.connection_kind == "remote_gateway":
            headers[TARGET_GATEWAY_ID_HEADER] = target.gateway_id
        if include_credentials:
            headers.update(get_registry(request).target_request_headers(target, gateway_connection_id=gateway_connection_id))
    elif include_credentials:
        headers["X-Local-Token"] = LOCAL_TOKEN
    return headers


def _response_headers(response: httpx.Response) -> dict[str, str]:
    return filter_hop_by_hop_headers(response.headers.items())


def _set_authoritative_header(
    headers: dict[str, str],
    name: str,
    value: str,
) -> None:
    """按大小写不敏感地写入 Gateway 自己的权威头部值。

    httpx 把上游响应头名统一小写，而这里写入的是规范拼写。若上游带了同名头部
    （嵌套 Gateway 也会带自己的 X-Backyard-Route-Revision），直接赋值会在同一个
    dict 里留下两个仅大小写不同的键；Starlette 原样序列化成两条同名头部，浏览器
    的大小写不敏感 get() 只取第一条，读到的是上游值而非本机权威值。先剔除全部
    同名条目再写入。
    """
    for key in [key for key in headers if key.lower() == name.lower()]:
        del headers[key]
    headers[name] = value


async def _stream_proxy_response(
    response: httpx.Response,
    route_lease: WorkspaceRouteLease,
    on_close: Callable[[], None] | None = None,
    can_disclose: Callable[[], bool] | None = None,
) -> AsyncIterator[bytes]:
    ndjson = response.headers.get("content-type", "").split(";", 1)[0] == EVENT_MEDIA_TYPE
    lines = RealtimeLines() if ndjson else None
    iterator = response.aiter_bytes()
    next_chunk = asyncio.create_task(anext(iterator))
    # NDJSON 使用响应 owner 的失效监听，覆盖读取及下游背压。有限 SSE 保留原路由信号。
    route_changed = asyncio.create_task(route_lease.invalidated.wait()) if lines is None else None
    try:
        while True:
            if route_changed is not None:
                completed, _ = await asyncio.wait(
                    (next_chunk, route_changed), return_when=asyncio.FIRST_COMPLETED,
                )
                if route_changed in completed:
                    yield b": gateway-route-invalidated\n\n"
                    return
            try:
                # 下游取消只中断等待；读取任务由 finally 取消一次并等待其关闭 socket，
                # 避免 ASGI 的重复取消打断 HTTPX 收尾后却先归还工作区租约。
                if ndjson:
                    async with asyncio.timeout(REALTIME_STALL_SECONDS):
                        chunk = await asyncio.shield(next_chunk)
                else:
                    chunk = await asyncio.shield(next_chunk)
            except StopAsyncIteration:
                if lines is not None:
                    lines.finish()
                return
            if can_disclose is not None and not can_disclose():
                error = SseErrorDTO(message="目标 Gateway 已撤销此订阅的读取权限")
                if ndjson:
                    yield _stream_error_frame(403, error.message)
                else:
                    yield f"\n\nevent: error\ndata: {error.model_dump_json()}\n\n".encode()
                return
            if lines is not None:
                for line in lines.feed(chunk):
                    is_realtime_error = realtime_frame(line).get("event") == REALTIME_ERROR_EVENT
                    yield line + b"\n"
                    if is_realtime_error:
                        return
            else:
                yield chunk
            next_chunk = asyncio.create_task(anext(iterator))
    except ValueError as error:
        if lines is None:
            raise
        yield _stream_error_frame(422, str(error))
    except TimeoutError:
        if lines is None:
            raise
        yield _stream_error_frame(504, "工作区实时订阅上游停止交付")
    finally:
        pending_tasks = [task for task in (next_chunk, route_changed) if task is not None]
        for task in pending_tasks:
            if not task.done():
                task.cancel()
        await run_cleanup_shielded(partial(close_upstream_response, response, pending_tasks, on_close))


def _stream_error_frame(status: int, message: str) -> bytes:
    return encode_event(REALTIME_ERROR_EVENT, {"status": status, "message": message}).encode()


async def _stream_invalidation(request: Request, lease: WorkspaceRouteLease,
                               can_disclose: Callable[[], bool] | None) -> bytes:
    if can_disclose is None:
        await lease.invalidated.wait()
    else:
        store: FederationPolicyStore = request.app.state.federation_policy_store
        retired = asyncio.create_task(lease.invalidated.wait())
        try:
            while not lease.invalidated.is_set():
                changed = store.changed
                if not can_disclose():
                    return _stream_error_frame(403, "目标 Gateway 已撤销此订阅的读取权限")
                policy = asyncio.create_task(changed.wait())
                try:
                    await asyncio.wait((retired, policy), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    policy.cancel()
                    await asyncio.gather(policy, return_exceptions=True)
        finally:
            retired.cancel()
            await asyncio.gather(retired, return_exceptions=True)
    return _stream_error_frame(503, "原工作区路由已退役")


async def _wait_for_workspace_runtime(
    request: HTTPConnection,
    target: WorkspaceTarget,
) -> None:
    """等待启动恢复任务的有界结果，再解析本地工作区路由。"""
    application = request.scope.get("app")
    if application is None:
        return
    restore_tasks = getattr(
        getattr(application, "state", None),
        "managed_runtime_restore_tasks",
        {},
    )
    if not isinstance(restore_tasks, dict):
        return
    restore_task = restore_tasks.get(target.workspace_id)
    if not isinstance(restore_task, asyncio.Task) or restore_task.done():
        if isinstance(restore_task, asyncio.Task) and restore_task.done():
            error = restore_task.exception()
            if error is not None:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "工作区后端启动失败: "
                        f"workspace_id={target.workspace_id}: {error}"
                    ),
                ) from error
        return
    try:
        await asyncio.wait_for(
            asyncio.shield(restore_task),
            timeout=WORKSPACE_RUNTIME_READY_WAIT_SECONDS,
        )
    except TimeoutError as error:
        raise HTTPException(
            status_code=503,
            detail=(
                "工作区后端在有限等待时间内未就绪，请稍后重试: "
                f"workspace_id={target.workspace_id}, "
                f"timeout_seconds={WORKSPACE_RUNTIME_READY_WAIT_SECONDS:g}"
            ),
        ) from error
    except Exception as error:
        raise HTTPException(
            status_code=503,
            detail=(
                "工作区后端启动失败: "
                f"workspace_id={target.workspace_id}: {error}"
            ),
        ) from error


async def _proxy_workspace_request(
    path: str,
    request: Request,
    *,
    auth: GatewayAuthContext | None,
    include_credentials: bool,
    target_workspace_id: WorkspaceSelector | None = None,
    navigation_route: WorkspaceQueryRoute | None = None,
    request_body: bytes | None = None,
    query_override: list[tuple[str, str]] | None = None,
    navigation_deadline_at: float | None = None,
    download_binding: NativeDownloadBinding | None = None,
    read_projection: Callable[[WorkspaceTarget], Response | None] | None = None,
    bind_navigation_actor: bool = False,
    composer_prediction: bool = False,
) -> Response:
    if "X-Backyard-Backend-Workspace-Id" in request.headers:
        raise HTTPException(status_code=400, detail="旧 Backend 工作区身份头已失效，请使用同一工作区 UUID")
    requested_gateway_id = parse_target_gateway_id(request.headers.get(TARGET_GATEWAY_ID_HEADER))
    registry = get_registry(request)
    local_gateway_id = load_proxy_gateway_id()
    header_workspace_id = request.headers.get("X-Backyard-Workspace-Id")
    path_workspace_id = path.split("/", 2)[1] if path.startswith("workspaces/") else None
    if path_workspace_id is not None and header_workspace_id is not None and path_workspace_id != header_workspace_id:
        raise HTTPException(status_code=400, detail="路径与请求头的工作区 UUID 不一致")
    requested_workspace_id = path_workspace_id if path_workspace_id is not None else header_workspace_id
    try:
        if target_workspace_id is not None:
            target = registry.resolve(target_workspace_id)
            # URI owner 已选定目标；通用入口的工作区头仅是当前界面上下文。
            if path_workspace_id is not None and target.workspace_id != path_workspace_id:
                raise ValueError("明确工作区目标与请求 UUID 不一致")
            if requested_gateway_id is not None and target.gateway_id != requested_gateway_id:
                raise ValueError("目标 Gateway 与选定工作区归属冲突")
        else:
            target = registry.resolve_request_target(requested_workspace_id, requested_gateway_id)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    proxy_target_to_proto(
        gateway_id=target.gateway_id,
        workspace_id=target.workspace_id,
        service="workspace_api",
        path=f"/{path}",
    )
    if (
        auth is not None
        and auth.kind == "federation"
        and target.connection_kind != "local"
    ):
        raise HTTPException(
            status_code=400,
            detail="bounded federation 禁止通过远程 Gateway 继续代理嵌套工作区",
        )
    connection_id = (download_binding.gateway_connection_id if download_binding is not None
                     else request.headers.get("X-Backyard-Gateway-Connection-Id"))
    if connection_id is not None and (not connection_id or target.connection_kind != "remote_gateway" or auth is None or auth.kind == "federation"):
        raise HTTPException(400, "明确 Gateway 连接只允许当前页面选择已关联的远端工作区")

    def acquire_route_reference() -> WorkspaceRouteLease:
        try:
            return registry.acquire_route_reference(target.key, streaming=False, gateway_connection_id=connection_id)
        except LookupError as error:
            raise HTTPException(404, detail=str(error)) from error

    segments = _workspace_path_segments(path)
    memory_request = segments[:1] == ["agent-memory"]
    if memory_request and (auth is None or requested_gateway_id is None or requested_workspace_id is None):
        raise HTTPException(400, "记忆代理需要明确的 Gateway 和工作区")
    private_input_request = request.method == "POST" and segments == ["mcp", "private-headers"]
    configuration_request = (bool(segments) and segments[0] == "config") or private_input_request
    history_evidence = (
        request.method == "POST" and (
            segments == ["sessions", "history", "evidence", "sources"]
            or segments[:4:2] == ["sessions", "threads"]
            and segments[4:] in (["history", "evidence"], ["history", "evidence", "validate"])
        )
    )
    file_download = segments in (["workspace", "files", "download"], ["resources", "browser-captures", "download"]) or (
        len(segments) == 4 and segments[0] == "sessions" and segments[2:] == ["attachments", "download"]
    )
    transfer = file_transfer_policy(request, segments)
    entry_capabilities = ()
    if auth is not None and auth.kind == "federation":
        entry_capabilities = await workspace_browser_capabilities(request, segments)
        if composer_prediction:
            entry_capabilities = ("read", "send")
        if len(segments) == 6 and segments[0] == "sessions" and segments[2] == "threads" and segments[4] == "status-notices":
            entry_capabilities = ("read",)
        if history_evidence or request.method == "GET" and segments == ["sessions", "history", "evidence", "events"]:
            entry_capabilities = ("read",)
    if transfer is not None and auth is not None:
        if requested_gateway_id is None or requested_workspace_id is None:
            raise HTTPException(400, "文件传输需要明确的 Gateway 和工作区")
        entry_capabilities = (*entry_capabilities, *transfer.capabilities)
    if auth is not None:
        for capability in entry_capabilities:
            require_federation_capability(request, auth, capability)
    capture_route = segments == ["resources", "browser-captures"]
    file_observation = segments == ["workspace", "files", "events"] or (capture_route and request.method == "GET")
    file_browse = segments[:2] == ["workspace", "files"] and (
        (request.method in {"GET", "HEAD"} and segments[2:] in ([], ["content"], ["raw"], ["directory-revision"]))
        or (request.method == "POST" and segments[2:] == ["references"])
    )
    file_receipt = segments == ["workspace", "files", "operations"]
    file_mutation = (
        segments[:2] == ["workspace", "files"] and (
            segments[2:] in (["entries"], ["copy"], ["paste"], ["relocations"])
            or request.method == "PUT" and segments[2:] == ["content"]
        )
        or capture_route and request.method == "DELETE"
    )
    if auth is not None and (file_observation or file_receipt or file_mutation):
        require_federation_capability(request, auth, "file_write" if file_mutation else "read")
    if (file_download or file_browse) and auth is not None:
        require_federation_capability(request, auth, "read")
    if configuration_request:
        if auth is None:
            raise RuntimeError("配置代理请求缺少已认证 Gateway 主体")
        require_federation_capability(request, auth, "configuration_read")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            require_federation_capability(request, auth, "configuration_write")
    api_path = "/api/v1/" + path.lstrip("/")
    event_stream_route = is_proxied_event_stream_path(request.method, api_path)
    upstream_timeout = transfer.timeout_seconds if transfer else UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS
    client = _http_client(
        request,
        streaming=bool(transfer and transfer.streaming_client) or file_download or _is_streaming_workspace_path(path),
    )
    stream_capability = transfer.stream_request_capability if transfer else None
    if stream_capability is not None and auth is not None and auth.kind == "federation":
        async def authorized_body() -> AsyncIterator[bytes]:
            async for chunk in request.stream():
                require_federation_capability(request, auth, stream_capability)
                yield chunk

        request_content = authorized_body()
    else:
        request_content = request_body if request_body is not None else (
            request.stream() if request.method in {"POST", "PUT", "PATCH", "DELETE"} else None
        )
    # 只为需要按主体对账的归档和目录操作注入本跳已认证的身份。
    navigation_actor = (
        _navigation_actor(auth)
        if bind_navigation_actor or transfer is not None or file_observation or file_receipt or file_mutation
        or (len(segments) == 5 and segments[0] == "sessions" and segments[2] == "threads"
            and (segments[4], request.method) in {("archival", "PUT"), ("deletion", "PUT"), ("deletion", "GET")})
        else None
    )
    if read_projection is not None and connection_id is None:
        lease = acquire_route_reference()
        try:
            # 当前路由与凭据有效时，领域入口才可披露公开投影。
            _proxy_headers(request, target, gateway_id=local_gateway_id, include_credentials=include_credentials)
            projection = read_projection(target)
            if projection is not None:
                return projection
        finally:
            registry.release_route_reference(lease, streaming=False)
    # 恢复发布需要原路由引用排空；等待就绪时不能先占用待发布路由。
    if target.connection_kind == "local":
        await _wait_for_workspace_runtime(request, target)
        target = registry.resolve(target.key)
    # 路由引用从获取到释放必须构成配对作用域：header 构造、重试解析
    # 中任何一步抛错，以及客户端在等待响应头时断连触发的取消，都必须归还这一份
    # 引用。整个处理流程包在一个 try 里，由 finally 兜底释放；同步闭包无需 shield
    # （finally 内的同步调用不可被取消打断），流式响应则把租约移交给响应体生成器
    # 的单释放点，移交前先重绑定标志，避免在这里被二次释放。
    response: httpx.Response | None = None
    target_url = ""
    reference_streaming = False
    reference_observation = False
    route_reference_released = False
    route_reference_handed_off = False
    route_lease = navigation_route.lease if navigation_route is not None else acquire_route_reference()

    def release_route_reference() -> None:
        nonlocal route_reference_released
        if route_reference_released:
            return
        route_reference_released = True
        if navigation_route is None:
            registry.release_route_reference(
                route_lease, streaming=reference_streaming, observation=reference_observation,
            )

    try:
        if target.connection_kind == "remote_gateway":
            if route_lease.remote is None:
                raise HTTPException(503, "远端 Gateway 工作区隧道未连接")
            try:
                target_url = build_upstream_url(
                    route_lease.remote.base_url,
                    ("api", "v1"),
                    path,
                )
            except ValueError as error:
                raise HTTPException(
                    status_code=400,
                    detail=str(error),
                ) from error
        else:
            try:
                backend_url = navigation_route.base_url if navigation_route is not None else registry.resolve_service_url(
                    target.key,
                    "workspace_api",
                )
            except LookupError as error:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "工作区后端正在启动或尚未连接，请稍后重试: "
                        f"workspace_id={target.workspace_id}"
                    ),
                ) from error
            try:
                target_url = build_upstream_url(
                    backend_url,
                    ("api", "v1"),
                    path,
                )
            except ValueError as error:
                raise HTTPException(
                    status_code=400,
                    detail=str(error),
                ) from error
        # 联邦凭据缺失/过期在这里响亮失败；此处抛错也必须归还上面持有的引用。
        target_gateway_id = workspace_owner(target).gateway_id
        if requested_gateway_id is not None and requested_gateway_id != target_gateway_id:
            raise HTTPException(status_code=400, detail="目标 Gateway 与选定工作区归属不一致")
        headers = _proxy_headers(
            request,
            target,
            gateway_id=local_gateway_id,
            include_credentials=include_credentials,
            navigation_actor=navigation_actor,
            gateway_connection_id=connection_id,
        )
        if memory_request and target.connection_kind == "local":
            assert auth is not None
            headers[MEMORY_ACTOR_HEADER] = auth.peer_gateway_id or local_gateway_id
        if configuration_request and target.connection_kind == "local":
            assert auth is not None  # 配置准入已在取得路由前核验。
            headers["X-Backyard-Service-Plugin-Runtime-Manage"] = (
                "true" if federation_capability_allowed(request, auth, "service_plugin_runtime_manage") else "false"
            )
        if transfer is not None and target.connection_kind == "local":
            headers = await transfer.native_headers(request, target, headers)
        if request_body is not None:
            # typed 请求已由路由 owner 重写，长度必须属于重写后的 UTF-8 字节。
            _set_authoritative_header(headers, "Content-Length", str(len(request_body)))
        if event_stream_route:
            _set_authoritative_header(headers, "Accept-Encoding", "identity")
        if navigation_deadline_at is not None:
            from app.services.infrastructure.resource_platform.navigation_contract import (
                NAVIGATION_DEADLINE_HEADER,
            )
            _set_authoritative_header(headers, NAVIGATION_DEADLINE_HEADER, str(navigation_deadline_at))
        forwarded = client.build_request(
            request.method,
            target_url,
            params=request.query_params.multi_items() if query_override is None else query_override,
            content=request_content,
            headers=headers,
        )
        # 等待运行时之后再核写入准入；不能借旧策略继续提交。
        if configuration_request:
            assert auth is not None
            require_federation_capability(request, auth, "configuration_read")
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                require_federation_capability(request, auth, "configuration_write")
        if history_evidence and auth is not None:
            require_federation_capability(request, auth, "read")
        if composer_prediction and auth is not None:
            require_federation_capability(request, auth, "read")
            require_federation_capability(request, auth, "send")
        if transfer is not None and auth is not None:
            for capability in transfer.capabilities:
                require_federation_capability(request, auth, capability)
        if navigation_route is not None:
            navigation_route.require_active()
        try:
            request.state.proxy_request = True
            response = await send_upstream_request(client, forwarded, response_headers_timeout_seconds=upstream_timeout)
            if stream_capability is not None and auth is not None and auth.kind == "federation":
                require_federation_capability(request, auth, stream_capability)
        except httpx.RequestError as error:
            if response is not None:
                await response.aclose()
                response = None
            logger.exception(
                "Gateway 工作区上游请求失败: request_id=%s, workspace_id=%s, "
                "method=%s, stage=upstream_request, error=%s",
                get_request_id(request), target.workspace_id,
                request.method, type(error).__name__,
            )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"无法连接工作区后端: workspace_id={target.workspace_id}, "
                    f"error_type={type(error).__name__}；请查看 Gateway 服务日志"
                ),
            ) from error
        except TimeoutError as error:
            logger.exception(
                "Gateway 工作区上游响应头等待超时: request_id=%s, workspace_id=%s, "
                "method=%s, stage=upstream_headers, timeout_seconds=%s",
                get_request_id(request), target.workspace_id,
                request.method, upstream_timeout,
            )
            raise HTTPException(
                status_code=504,
                detail=(
                    "工作区后端在有限等待时间内未返回响应头: "
                    f"{target_url}, "
                    f"timeout_seconds={upstream_timeout:g}"
                ),
            ) from error
        media_type = response.headers.get("content-type")
        if composer_prediction:
            try:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 16 * 1024:
                        raise HTTPException(502, "输入预测响应超出大小上限")
                    body.extend(chunk)
            finally:
                await response.aclose()
            if route_lease.invalidated.is_set():
                raise HTTPException(409, "输入预测的路由已失效")
            if auth is not None:
                require_federation_capability(request, auth, "read")
                require_federation_capability(request, auth, "send")
            return Response(content=bytes(body), status_code=response.status_code,
                            headers=_response_headers(response), media_type=media_type)
        event_stream = bool(media_type and media_type.split(";", 1)[0] in {"text/event-stream", "application/x-ndjson"})
        if event_stream_route:
            checked = await budgeted_realtime_response(response)
            if not checked.is_success:
                return Response(content=checked.content, status_code=checked.status_code,
                                headers=_response_headers(checked), media_type=media_type)
        if (configuration_request or history_evidence) and not event_stream:
            try:
                body = await response.aread()
            finally:
                await response.aclose()
            assert auth is not None
            require_federation_capability(request, auth, "configuration_read" if configuration_request else "read")
            return Response(content=body, status_code=response.status_code,
                            headers=_response_headers(response), media_type=media_type)
        if navigation_deadline_at is not None:
            # 导航是有界 JSON；完整消费后再交付，避免流式响应绕过路由总期限。
            try:
                body = await response.aread()
            finally:
                await response.aclose()
            return Response(content=body, status_code=response.status_code,
                            headers=_response_headers(response), media_type=media_type)
        if event_stream:
            headers = _response_headers(response)
            # 路由 revision 是本机权威信息，上游的同名头部一律被这里覆盖。
            _set_authoritative_header(
                headers,
                "X-Backyard-Route-Revision",
                route_lease.token,
            )
            ndjson = media_type.split(";", 1)[0] == EVENT_MEDIA_TYPE
            observation = ndjson and is_realtime_subscription_path(request.method, api_path)
            registry.promote_route_reference(route_lease, observation=observation)
            reference_streaming = True
            reference_observation = observation
            can_disclose = None
            if auth is not None and auth.kind == "federation":
                can_disclose = partial(federation_capability_allowed, request, auth,
                                       "configuration_read" if configuration_request else "read")
            route_reference_handed_off = True
            return ProxyStreamingResponse(
                _stream_proxy_response(
                    response,
                    route_lease,
                    release_route_reference,
                    can_disclose,
                ),
                status_code=response.status_code,
                media_type=media_type,
                headers=headers,
                invalidation=partial(_stream_invalidation, request, route_lease, can_disclose) if ndjson else None,
                close=partial(close_upstream_response, response, (), release_route_reference),
            )
        headers = _response_headers(response)
        # 非事件类的流式响应体仍持有这份引用，直到 body 真正结束才由 on_close 归还。
        route_reference_handed_off = True
        return ProxyStreamingResponse(
            UpstreamResponseBody(response, release_route_reference),
            status_code=response.status_code,
            headers=headers,
            media_type=media_type,
        )
    finally:
        # 客户端断连会在任意 await 点抛出 CancelledError；引用释放是同步闭环，
        # 放在 finally 里即可保证归还，且取消仍会继续向上传播。已移交给响应体
        # 生成器的引用不在这里释放，由生成器的 on_close 单点归还。
        if not route_reference_handed_off:
            release_route_reference()
            if response is not None and not response.is_closed:
                await run_cleanup_shielded(response.aclose)


async def _proxy_context_request(
    request: Request,
    query: SessionContextReadRequest | SessionContextSearchRequest,
    *,
    auth: GatewayAuthContext,
) -> Response:
    """结构化 URI 由原 registry 选归属路由，目标上下文 owner 决定内容。"""
    search = isinstance(query, SessionContextSearchRequest)
    try:
        resource = parse_session_context_ref(
            resource_identity=query.resource_identity, uri=query.uri, scope=query.scope,
            local_gateway_id=request.app.state.gateway_id,
        )
        requested_gateway_id = parse_target_gateway_id(request.headers.get(TARGET_GATEWAY_ID_HEADER))
        if requested_gateway_id is not None and requested_gateway_id != (resource.gateway_authority or request.app.state.gateway_id):
            raise HTTPException(status_code=400, detail="目标 Gateway 与上下文 URI 归属不一致")
        query = query.model_copy(update={"uri":resource.uri})
        if resource.gateway_authority is None and resource.scope == "workspace":
            targets = [
                target for target in get_registry(request).targets()
                if target.connection_kind == "local" and target.workspace_id == resource.scope_id
            ]
            if not targets:
                raise HTTPException(status_code=404, detail="上下文 workspace 未注册或不存在")
            if len(targets) != 1:
                raise RuntimeError("多个本地 Gateway route 指向同一上下文 workspace")
            return await _proxy_workspace_request(
                "context/search" if search else "context/read", request,
                auth=auth, include_credentials=True,
                target_workspace_id=targets[0].workspace_id,
                request_body=query.model_dump_json().encode("utf-8"),
            )
        if auth.kind == "federation":
            raise HTTPException(status_code=400, detail="bounded federation 上下文资源必须通过原 read grant relay")
        service = request.app.state.federation_rpc_service
        target = ContextGrantTarget(
            gateway_id=resource.gateway_authority or service.gateway_id,
            resource_identity=str(resource.resource_identity), uri=resource.uri, scope=resource.scope,
        )
        connection_id = request.headers.get("X-Backyard-Gateway-Connection-Id")
        if connection_id is not None and resource.scope == "workspace":
            registry = get_registry(request)
            try:
                workspace = registry.resolve_request_target(resource.scope_id, target.gateway_id)
                registry.remote_connection_for_target(workspace, connection_id=connection_id)
            except LookupError as error:
                raise HTTPException(404, detail=str(error)) from error
        envelope = ContextQueryRequest(
            source_gateway_id=service.gateway_id, resource_target=target,
            read=None if search else query, search=query if search else None,
        )
        result = await service.relay_operation(
            target=target, operation="read", body=envelope.model_dump(mode="json"),
            deadline_at=time.time() + FEDERATION_DEADLINE_SECONDS,
            connection_id=connection_id,
        )
        while isinstance(result.get("result"), dict) and "relayed_by" in result:
            result = result["result"]
    except FederationError as error:
        raise HTTPException(status_code=409, detail=error.to_wire()) from error
    except (ResourceUriGrammarError, ResourceUriResolveError) as error:
        raise HTTPException(
            status_code=400, detail={"code":error.reason_code,"message":str(error)},
        ) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    request_id = get_request_id(request)
    return Response(
        content=APIResponse(data=result, request_id=request_id).model_dump_json(),
        media_type="application/json", headers={"X-Request-ID":request_id},
    )


@router.api_route("/api/v1/context/read", methods=["POST"])
async def proxy_context_read(
    payload: SessionContextReadRequest,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> Response:
    return await _proxy_context_request(request, payload, auth=auth, )


@router.api_route("/api/v1/context/search", methods=["POST"])
async def proxy_context_search(
    payload: SessionContextSearchRequest,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> Response:
    return await _proxy_context_request(request, payload, auth=auth, )


router.include_router(file_transfer_router)


@router.get("/api/gateway/files/download-binding")
async def bind_native_download(
    request: Request,
    _: Annotated[str, Depends(verify_gateway_token)],
    path: Annotated[str | None, Query(min_length=1)] = None,
    scope: WorkspaceFileScope = "workspace",
    session_id: CanonicalSessionId | None = None,
    thread_id: CanonicalThreadId | None = None,
    uri: Annotated[str | None, Query(min_length=1)] = None,
) -> Response:
    if (path is None) == (uri is None):
        raise HTTPException(400, "下载交接需要一个文件路径或产物 URI")
    if session_id is None and thread_id is not None:
        raise HTTPException(400, "附件下载必须明确会话归属")
    registry = get_registry(request)
    try:
        target = registry.resolve_request_target(
            request.headers.get("X-Backyard-Workspace-Id"),
            parse_target_gateway_id(request.headers.get(TARGET_GATEWAY_ID_HEADER)),
        )
    except (ValueError, RuntimeError) as error:
        raise HTTPException(400, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    connection_id = request.headers.get("X-Backyard-Gateway-Connection-Id")
    if uri is not None:
        if session_id is not None or scope != "workspace":
            raise HTTPException(400, "浏览器产物只属于 URI 指定的工作区")
        try:
            resource = parse_resource_uri(uri, local_gateway_id=target.gateway_id)
        except ResourceUriGrammarError as error:
            raise HTTPException(400, str(error)) from error
        if (resource.kind, resource.scope, resource.scope_id, resource.gateway_authority) != (
            "browser-captures", "workspace", target.workspace_id, None,
        ):
            raise HTTPException(403, "浏览器产物 URI 与所选工作区不一致")
        endpoint, query = BROWSER_CAPTURE_DOWNLOAD, [("uri", uri)]
        if target.connection_kind == "remote_gateway":
            try:
                connection_id = registry.remote_connection_for_target(target, connection_id=connection_id).connection_id
            except LookupError as error:
                raise HTTPException(404, str(error)) from error
    elif session_id is None:
        assert path is not None
        endpoint = DOWNLOAD_PATH
        query = [("path", path), ("scope", scope)]
    else:
        assert path is not None
        endpoint = f"sessions/{session_id}/attachments/download"
        query = [("file_id", path)]
        if thread_id is not None:
            query.append(("thread_id", thread_id))
    binding = NativeDownloadBinding(target.key, endpoint, tuple(query), connection_id)
    preflight = await _proxy_workspace_request(
        endpoint, request, auth=GatewayAuthContext(kind="local"), include_credentials=True,
        target_workspace_id=target.key, query_override=[*query, ("check_only", "true")], download_binding=binding,
    )
    if preflight.status_code != 204:
        return preflight
    await preflight.body_iterator.aclose()
    binding_id = secrets.token_urlsafe(24)
    request.app.state.native_download_bindings[binding_id] = binding
    return JSONResponse(
        APIResponse(data={"url": f"/api/gateway/files/download/{binding_id}"},
                    request_id=get_request_id(request)).model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/gateway/files/download/{binding_id}", include_in_schema=False)
async def native_download(
    binding_id: str,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_download_access)],
) -> Response:
    if auth.kind != "local":
        raise HTTPException(403, "下载交接只接受发起 Gateway 的本机访问凭据")
    binding = request.app.state.native_download_bindings.get(binding_id)
    if binding is None:
        raise HTTPException(404, "下载交接已过期或不存在")
    return await _proxy_workspace_request(
        binding.endpoint, request, auth=auth, include_credentials=True,
        target_workspace_id=binding.target, query_override=list(binding.query), download_binding=binding,
    )


@router.api_route(
    "/api/v1/{path:path}",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def proxy_workspace_api(
    path: str,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> Response:
    segments = _workspace_path_segments(path)
    if request.method == "POST" and len(segments) == 5 and segments[::2] == ["sessions", "threads", "composer-predictions"]:
        if not path.startswith("workspaces/"):
            raise HTTPException(400, "输入预测必须指定工作区路径")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > COMPOSER_PREDICTION_BODY_BYTES:
                raise HTTPException(413, "输入预测请求超出大小上限")
            body.extend(chunk)
        async with cancel_on_client_disconnect(request):
            return await _proxy_workspace_request(
                path, request, auth=auth, include_credentials=True, request_body=bytes(body), composer_prediction=True,
            )
    return await _proxy_workspace_request(
        path,
        request,
        auth=auth,
        include_credentials=True,
    )


@router.post("/api/gateway/internal/agent-memory/route", include_in_schema=False)
def resolve_agent_memory_route(
    payload: MemoryTarget,
    request: Request,
    _: Annotated[str, Depends(verify_gateway_token)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MemoryTarget]:
    registry = get_registry(request)
    try:
        target = registry.resolve_request_target(payload.workspace_id, payload.gateway_id)
        if target.connection_kind == "remote_gateway":
            connection = registry.remote_connection_for_target(target, connection_id=payload.connection_id)
            payload = payload.model_copy(update={"connection_id": connection.connection_id})
        elif payload.connection_id is not None:
            raise ValueError("本地工作区不接受远端 Gateway 连接")
    except LookupError as error:
        raise HTTPException(404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    return APIResponse(data=payload, request_id=request_id)


@router.websocket("/api/v1/debug/node/runs/{run_id}/dap")
async def proxy_node_debug_dap(
    websocket: WebSocket,
    run_id: str,
    gateway_id: str,
    workspace_id: CanonicalWorkspaceId,
    gateway_connection_id: str | None = None,
) -> None:
    """把冻结的 Debug run DAP 连接送到其 Workspace route owner。"""
    registry = get_registry(websocket)
    route_lease: WorkspaceRouteLease | None = None
    try:
        if websocket.query_params.get("token") is not None:
            auth = verify_gateway_access(
                x_local_token=websocket.headers.get("x-local-token") or websocket.query_params["token"],
                x_backyard_federation_token=websocket.headers.get("x-backyard-federation-token"),
            )
        else:
            auth = verify_gateway_access(
                x_local_token=websocket.headers.get("x-local-token"),
                x_backyard_federation_token=websocket.headers.get("x-backyard-federation-token"),
            )
        require_federation_capability(websocket, auth, "send")
        require_federation_capability(websocket, auth, "read")

        requested_gateway_id = parse_target_gateway_id(gateway_id)
        header_gateway_id = parse_target_gateway_id(websocket.headers.get(TARGET_GATEWAY_ID_HEADER))
        if requested_gateway_id is None or (
            header_gateway_id is not None and header_gateway_id != requested_gateway_id
        ):
            raise ValueError("Debug DAP 目标 Gateway 身份缺失或与请求头冲突")
        header_workspace_id = websocket.headers.get("x-backyard-workspace-id")
        if header_workspace_id is not None and header_workspace_id != workspace_id:
            raise ValueError("Debug DAP Workspace 身份与请求头冲突")
        target = registry.resolve_request_target(workspace_id, requested_gateway_id)
        if target.gateway_id != requested_gateway_id:
            raise ValueError("Debug DAP Workspace 不属于指定 Gateway")
        if auth.kind == "federation" and target.connection_kind != "local":
            raise HTTPException(400, "联邦入站请求不能继续 Relay 到远端 Gateway")

        header_connection = websocket.headers.get("X-Backyard-Gateway-Connection-Id")
        if header_connection is not None and gateway_connection_id is not None and header_connection != gateway_connection_id:
            raise ValueError("Debug DAP 的 Gateway 连接头部与查询冲突")
        connection_id = header_connection if header_connection is not None else gateway_connection_id
        if connection_id is not None and (
            not connection_id or target.connection_kind != "remote_gateway"
            or auth.kind == "federation"
        ):
            raise HTTPException(400, "明确 Gateway 连接只允许本机请求选择已关联的远端工作区")
        if target.connection_kind == "local":
            await _wait_for_workspace_runtime(websocket, target)
            target = registry.resolve_request_target(workspace_id, requested_gateway_id)
        route_lease = registry.acquire_route_reference(
            target.key, streaming=True, gateway_connection_id=connection_id,
        )
        if target.connection_kind == "remote_gateway":
            if route_lease.remote is None:
                raise LookupError("远端 Gateway 工作区隧道未连接")
            backend_url = route_lease.remote.base_url
        else:
            backend_url = registry.resolve_service_url(target.key, "workspace_api")
        owner_parameters = {
            name: value for name, value in websocket.query_params.items()
            if name in {"session_id", "thread_id", "configuration_id"}
        }
        upstream_http_url = build_upstream_url(
            backend_url,
            ("api", "v1") if target.connection_kind == "local" else (),
            f"debug/node/runs/{run_id}/dap" if target.connection_kind == "local"
            else f"api/v1/debug/node/runs/{run_id}/dap",
        ).copy_merge_params({
            "gateway_id": target.gateway_id, "workspace_id": target.workspace_id,
            **owner_parameters,
        })
        upstream_url = str(upstream_http_url.copy_with(
            scheme="wss" if upstream_http_url.scheme == "https" else "ws",
        ))
        headers = _proxy_headers(
            websocket, target, gateway_id=registry.gateway_id, gateway_connection_id=connection_id,
        )
        # 本跳握手由 websockets 创建，不能把浏览器的 key／version 等再次加入。
        headers = {key: value for key, value in headers.items()
                   if not key.lower().startswith("sec-websocket-")}
        headers["X-Request-ID"] = get_request_id(websocket)
        protocols = websocket.scope.get("subprotocols") or None

        async def relay() -> None:
            async with connect(
                upstream_url, additional_headers=headers, subprotocols=protocols, proxy=None,
                compression=None, max_queue=1, write_limit=256 * 1024,
                open_timeout=10, close_timeout=5,
            ) as upstream:
                await websocket.accept(subprotocol=upstream.subprotocol)
                await run_channel(
                    relay_websocket_client_to_upstream(websocket, upstream),
                    relay_websocket_upstream_to_client(websocket, upstream, send_timeout=10),
                )

        async def watch_access() -> None:
            async def retired() -> None:
                assert route_lease is not None
                await route_lease.invalidated.wait()

            if auth.kind == "local":
                await retired()
            else:
                policy_store = websocket.app.state.federation_policy_store

                async def policy() -> None:
                    while True:
                        changed = policy_store.changed
                        require_federation_capability(websocket, auth, "send")
                        require_federation_capability(websocket, auth, "read")
                        await changed.wait()

                await run_channel(retired(), policy())
            raise LookupError("Debug DAP Workspace route 已退役")

        await run_channel(relay(), watch_access())
    except PermissionError as error:
        await websocket.send_denial_response(JSONResponse(
            status_code=403, content={"detail": str(error), "request_id": get_request_id(websocket)},
        ))
    except HTTPException as error:
        if websocket.application_state == WebSocketState.CONNECTING:
            await websocket.send_denial_response(JSONResponse(
                status_code=error.status_code,
                content={"detail": error.detail, "request_id": get_request_id(websocket)},
            ))
        else:
            await close_channel(websocket, code=1008, reason="debug_access_revoked")
    except (LookupError, ValueError) as error:
        if websocket.application_state == WebSocketState.CONNECTING:
            await websocket.send_denial_response(JSONResponse(
                status_code=409, content={"detail": str(error), "request_id": get_request_id(websocket)},
            ))
        else:
            await close_channel(websocket, code=1008, reason="debug_target_retired")
    except InvalidStatus as error:
        await websocket.send_denial_response(Response(
            bytes(error.response.body), status_code=error.response.status_code,
            headers=filter_hop_by_hop_headers((key, value) for key, value in error.response.headers.raw_items()
                if key.lower() not in GATEWAY_PROXY_DROPPED_HEADERS | {"set-cookie"}),
        ))
    except (ConnectionClosed, WebSocketDisconnect):
        await close_channel(websocket)
    except TimeoutError:
        if websocket.application_state == WebSocketState.CONNECTING:
            await websocket.send_denial_response(JSONResponse(status_code=504, content={
                "detail": "Debug DAP Backend 连接超时", "request_id": get_request_id(websocket),
            }))
        else:
            async with asyncio.timeout(2):
                await close_channel(websocket, code=1013, reason="dap_observer_stalled")
    except Exception:
        logger.exception("Debug DAP Backend 连接失败: request_id=%s run_id=%s",
            get_request_id(websocket), run_id)
        await close_channel(websocket, code=1011, reason="debug_backend_unavailable")
    finally:
        if route_lease is not None:
            registry.release_route_reference(route_lease, streaming=True)
