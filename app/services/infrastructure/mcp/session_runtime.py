"""每个 Server 在自己的 task 中创建并关闭 SDK session。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeAlias
from uuid import uuid4

import anyio
import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from backyard_plugin_sdk.mcp import mcp_request_invocation
from langchain_core.tools import BaseTool

from app.core.gateway_credentials import get_gateway_local_token
from app.core.workspace_identity import read_workspace_id
from app.protocol.gateway_http import (
    EXECUTION_BOUND_MCP_SERVICE,
    GATEWAY_REGISTRATION_ID_HEADER,
    REVERSE_DESKTOP_CHANNEL_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.internal_v2.mcp import McpServiceRouteDTO
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.mcp.config import McpServerConfig
from app.services.infrastructure.mcp.invocation import CancellableMcpClientSession
from app.services.infrastructure.mcp.oauth import (
    McpOAuthProvider,
    is_authorization_required,
)
from app.services.infrastructure.mcp.private_inputs import McpPrivateInputStore
from app.services.infrastructure.mcp.tool_adapter import list_mcp_tools
from app.services.infrastructure.mcp.tool_definitions import PluginToolSource
from mcp import types as mcp_types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService

McpChangeNotifyCallback: TypeAlias = Callable[[], None]


class McpServerSessionPort(Protocol):
    async def list_tools(self) -> list[BaseTool]: ...

    def supports_tool_list_changed(self) -> bool: ...


McpSessionFactory: TypeAlias = Callable[
    [McpServerConfig, McpChangeNotifyCallback],
    AbstractAsyncContextManager[McpServerSessionPort],
]


class _GatewayMcpTransport(httpx.AsyncBaseTransport):
    """只在传输边界换目标，MCP/OAuth SDK 始终看到原始请求 URL。"""

    def __init__(self, *, gateway_url: str, endpoint_url: str, endpoint_headers: dict[str, str],
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport or httpx.AsyncHTTPTransport(trust_env=False)
        self._proxy_url = httpx.URL(gateway_url)
        self._endpoint_url = httpx.URL(endpoint_url).copy_with(query=None)
        self._endpoint_headers = endpoint_headers

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        target_url = request.url
        headers = dict(request.headers.items())
        if target_url.copy_with(query=None) == self._endpoint_url:
            headers.update(self._endpoint_headers)
        headers["X-Local-Token"] = get_gateway_local_token()
        headers["X-Backyard-MCP-Endpoint"] = str(target_url.copy_with(query=None))
        proxy_request = httpx.Request(
            request.method,
            self._proxy_url.copy_merge_params(tuple(target_url.params.multi_items())),
            headers=headers,
            stream=request.stream,
            extensions=request.extensions,
        )
        response = await self._transport.handle_async_request(proxy_request)
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            stream=_GatewayMcpResponseStream(response),
            request=request,
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._transport.aclose()


class _GatewayMcpResponseStream(httpx.AsyncByteStream):
    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    async def __aiter__(self):
        async for chunk in self._response.aiter_raw():
            yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()


class _PluginReplyStream(httpx.AsyncByteStream):
    """SDK 会吞掉 SSE 正文中断，未收到 event ID 时既不恢复也不结束原请求。"""

    def __init__(self, stream: httpx.AsyncByteStream, invalidate: Callable[[httpx.HTTPError], None]) -> None:
        self._stream = stream
        self._invalidate = invalidate

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except httpx.HTTPError as error:
            self._invalidate(error)
            raise

    async def aclose(self) -> None:
        await self._stream.aclose()


class _McpServerSession:
    def __init__(self, session: ClientSession, source: PluginToolSource | None = None,
                 config_service: ConfigService | None = None, workspace_id: str | None = None) -> None:
        self._session = session
        self._source = source
        self._config_service = config_service
        self._workspace_id = workspace_id

    async def list_tools(self) -> list[BaseTool]:
        tools = await list_mcp_tools(self._session, source=self._source, workspace_id=self._workspace_id)
        source = self._source
        if source is not None and self._config_service is not None:
            binding = PluginBinding(package_id=source.package_id, plugin_id=source.plugin_id,
                                    package_version=source.package_version, workspace_id=source.workspace_id, enabled=True)
            for tool in tools:
                ui = self._config_service.get_plugin_tool_ui(tool.name, binding=binding, service_id=source.service_id)
                if ui is not None:
                    tool.metadata = {**(tool.metadata or {}), "ui": ui.model_dump(mode="json", exclude_none=True)}
        return tools

    def supports_tool_list_changed(self) -> bool:
        capabilities = self._session.get_server_capabilities()
        return bool(
            capabilities and capabilities.tools and capabilities.tools.listChanged
        )


@asynccontextmanager
async def _managed_command(client: httpx.AsyncClient, url: str, server: McpServerConfig) -> AsyncIterator[str]:
    if server.stdio is None:
        yield url
        return
    base = httpx.URL(url)
    path = f"{base.path}managed/{server.server_id}/{uuid4().hex}"
    lease = base.copy_with(path=path + "/lease")
    client.headers["X-Backyard-Resource-Owner"] = "workspace-mcp"
    async with client.stream("POST", lease, json=server.stdio, timeout=None) as response:
        response.raise_for_status()
        frames = response.aiter_lines()
        if await anext(frames) != "ready":
            raise RuntimeError("MCP 插件未确认专属命令启动")
        closing = False

        async def watch_command() -> None:
            async for frame in frames:
                if not closing or frame != "stopped":
                    raise RuntimeError("MCP stdio 命令异常结束")
            if not closing:
                raise RuntimeError("MCP stdio 命令管理流已中断")

        async with anyio.create_task_group() as group:
            group.start_soon(watch_command)
            try:
                yield str(base.copy_with(path=path))
            finally:
                closing = True
                with anyio.CancelScope(shield=True):
                    stopped = await client.delete(lease, timeout=15)
                    stopped.raise_for_status()
                group.cancel_scope.cancel()


@asynccontextmanager
async def production_mcp_session_factory(
    server: McpServerConfig,
    on_tools_list_changed: McpChangeNotifyCallback,
    *,
    workspace_root: Path | None = None,
    oauth_provider: McpOAuthProvider | None = None,
    config_service: ConfigService | None = None,
    service_route: McpServiceRouteDTO | None = None,
) -> AsyncIterator[McpServerSessionPort]:
    auth = oauth_provider
    route_identity: dict[str, str] = {}
    route_invalidated = asyncio.Event()
    route_error: McpPluginInstanceChanged | httpx.HTTPError | None = None
    unavailable_reason: str | None = None
    caller_workspace_id = None
    if server.oauth is not None and auth is None:
        if workspace_root is None:
            raise ValueError("MCP OAuth session 必须显式指定所属工作区")
        auth = McpOAuthProvider(server=server, workspace_root=workspace_root)

    if server.transport == "plugin":
        service_ref = server.service
        if service_ref is None or config_service is None or workspace_root is None:
            raise ValueError("MCP 插件服务连接缺少原 Workspace 配置 owner 或服务引用")
        caller_workspace_id = read_workspace_id(workspace_root)
        if service_ref.workspace_id is not None and service_ref.workspace_id != caller_workspace_id:
            raise ValueError("MCP 插件实例不属于当前工作区")
        headers = {
            "X-Backyard-Workspace-Id": caller_workspace_id,
            "X-Backyard-Gateway-Id": service_ref.gateway_id,
            TARGET_GATEWAY_ID_HEADER: service_ref.gateway_id,
        }
        bound = (service_ref.package_id, service_ref.plugin_id, service_ref.service_id) == EXECUTION_BOUND_MCP_SERVICE
        if bound:
            if service_ref.workspace_id is not None:
                raise ValueError("受管 MCP 需要 Gateway 级服务")
            source_gateway = os.environ.get("BACKYARD_GATEWAY_ID")
            if not source_gateway:
                raise McpServiceUnavailable("外接 Backend 无法确认同机桌面服务，请在执行主机上使用 Gateway 托管工作区")
            if service_ref.gateway_id != source_gateway:
                if service_route is None:
                    raise McpServiceUnavailable("请重新选择已授权的目标 Gateway 连接和桌面服务")
                headers.update({
                    "X-Backyard-Gateway-Id": source_gateway,
                    "X-Backyard-Gateway-Connection-Id": service_route.gateway_connection_id,
                    GATEWAY_REGISTRATION_ID_HEADER: service_route.registration_id,
                    "X-Backyard-Plugin-Instance-Id": service_route.instance_id,
                })
                if service_route.reverse_channel_id:
                    headers[REVERSE_DESKTOP_CHANNEL_HEADER] = service_route.reverse_channel_id
            headers["X-Backyard-Backend-Generation"] = os.environ["BACKYARD_BACKEND_GENERATION"]

        url = GatewayTransportConnection(
            gateway_url=os.environ.get("BACKYARD_GATEWAY_URL"),
            config_service=config_service
        ).resolve_gateway_url()
        params = {"package_version": service_ref.package_version}
        if service_ref.workspace_id is not None:
            params["workspace_id"] = service_ref.workspace_id
        session_url = str(httpx.URL(
            f"{url}/api/gateway/service-plugins/{service_ref.package_id}/{service_ref.plugin_id}"
            f"/services/{service_ref.service_id}/", params=params,
        ))
        headers["X-Local-Token"] = get_gateway_local_token()

        async def pin_instance(request: httpx.Request) -> None:
            instance_id = route_identity.get("instance_id")
            if instance_id is not None:
                request.headers["X-Backyard-Plugin-Instance-Id"] = instance_id
                if bound:
                    request.headers["X-Backyard-Plugin-Package-Digest"] = route_identity["package_digest"]
            if bound and request.method == "POST":
                invocation = mcp_request_invocation(json.loads(await request.aread()))
                if invocation is not None:
                    request.headers["X-Request-ID"] = invocation.request_id

        def reply_failed(error: httpx.HTTPError) -> None:
            nonlocal route_error, unavailable_reason
            unavailable_reason = "目标桌面服务回执传输中断，请核实实际执行结果后重新连接"
            route_error = error
            route_invalidated.set()

        async def capture_instance(response: httpx.Response) -> None:
            nonlocal route_error, unavailable_reason
            detail = None
            if not response.is_success:
                if bound and not route_identity and response.request.method == "POST":
                    if response.status_code == 409 and "X-Backyard-Plugin-Instance-Id" not in response.headers:
                        unavailable_reason = "目标 Gateway 的桌面插件绑定不可用，请核对启用状态与版本"
                    elif response.status_code in {502, 504}:
                        unavailable_reason = f"无法连接目标桌面服务（HTTP {response.status_code}）"
                    elif response.status_code == 503 and response.headers.get("X-Backyard-Plugin-Gateway-Id") == service_ref.gateway_id:
                        await response.aread()
                        unavailable_reason = {
                            "desktop_unavailable": "目标电脑缺少受支持的交互桌面或会话总线",
                            "driver_unavailable": "目标电脑的桌面驱动未就绪，请检查插件运行状态",
                        }.get(response.json()["detail"]["code"])
                if route_identity and response.status_code in {401, 403, 404, 409}:
                    detail = f"Gateway MCP 原插件连接已失效: HTTP {response.status_code}"
                    if bound:
                        unavailable_reason = detail
            elif response.headers.get("X-Backyard-Plugin-Gateway-Id") != service_ref.gateway_id:
                detail = "Gateway MCP 插件响应来自不同目标"
            elif service_route is not None and response.headers.get("X-Backyard-Plugin-Instance-Id") != service_route.instance_id:
                detail = "Gateway MCP 插件响应与已选实例不符"
            else:
                for key, header in (("instance_id", "X-Backyard-Plugin-Instance-Id"),
                                    ("package_digest", "X-Backyard-Plugin-Package-Digest")):
                    value = response.headers.get(header)
                    if not value:
                        detail = f"Gateway MCP 插件响应缺少实际来源身份: {header}"
                        break
                    if route_identity.setdefault(key, value) != value:
                        detail = "Gateway MCP 请求改投了不同插件实例或包"
                        break
            if detail is not None:
                route_error = McpPluginInstanceChanged(detail)
                route_invalidated.set()
                raise route_error
            if bound and response.is_success and response.request.method == "POST":
                assert isinstance(response.stream, httpx.AsyncByteStream)
                response.stream = _PluginReplyStream(response.stream, reply_failed)

        client = httpx.AsyncClient(
            trust_env=False,
            headers=headers,
            auth=auth,
            follow_redirects=False,
            timeout=httpx.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
            transport=httpx.AsyncHTTPTransport(trust_env=False),
        )
        client.event_hooks["request"].append(pin_instance)
        client.event_hooks["response"].append(capture_instance)
    else:
        connection = server.connection
        if connection is None or connection["transport"] != "streamable_http":
            raise ValueError("MCP 外部 HTTP 配置缺少 Streamable HTTP endpoint")
        external_url = connection["url"]
        endpoint_headers = dict(connection.get("headers") or {})
        if config_service is None:
            raise ValueError("外部 MCP 连接缺少 Gateway 配置 owner")
        if server.private_headers:
            if workspace_root is None:
                raise ValueError("MCP 私有 header session 必须显式指定所属工作区")
            store = McpPrivateInputStore(workspace_root=workspace_root, config_service=config_service)
            for reference in server.private_headers:
                endpoint_headers[reference.header_name] = await store.resolve(
                    reference,
                    server_id=server.server_id,
                    header_name=reference.header_name,
                    endpoint=external_url,
                )
        gateway_url = GatewayTransportConnection(
            gateway_url=os.environ.get("BACKYARD_GATEWAY_URL"),
            config_service=config_service,
        ).resolve_gateway_url()
        proxy_url = f"{gateway_url}/api/gateway/mcp/upstream"
        client = httpx.AsyncClient(
            trust_env=False,
            auth=auth,
            follow_redirects=False,
            timeout=httpx.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
            transport=_GatewayMcpTransport(
                gateway_url=proxy_url,
                endpoint_url=external_url,
                endpoint_headers=endpoint_headers,
            ),
        )
        session_url = external_url

    async def message_handler(message: object) -> None:
        if isinstance(message, mcp_types.ServerNotification) and isinstance(
            message.root,
            mcp_types.ToolListChangedNotification,
        ):
            on_tools_list_changed()

    transport_failure: BaseException | None = None

    async def watch_plugin_route() -> None:
        # SDK 会吞掉后台 GET 重连异常；沿同一响应判失效，结束原 session，不能继续伪报 ready。
        await route_invalidated.wait()
        assert route_error is not None
        raise route_error

    async with client:
        try:
            async with anyio.create_task_group() as group:
                if server.service is not None:
                    group.start_soon(watch_plugin_route)
                try:
                    async with (
                        _managed_command(client, session_url, server) as endpoint,
                        streamable_http_client(endpoint, http_client=client) as (read, write, _),
                        CancellableMcpClientSession(read, write, message_handler=message_handler) as session,
                    ):
                        await session.initialize()
                        source = None
                        if server.service is not None:
                            source = PluginToolSource.from_metadata({
                                **server.service.model_dump(), **route_identity, "contract_version": 1,
                            })
                        yield _McpServerSession(session, source, config_service, caller_workspace_id)
                finally:
                    group.cancel_scope.cancel()
        except* (httpx.HTTPError, McpPluginInstanceChanged) as error:
            # SDK task group 已排空；还须等外层 client 正常关闭，才能确认本地释放。
            # 混合异常的其余原因仍直接抛出，不把真实清理失败归为通信失败。
            transport_failure = error
    if transport_failure is not None:
        if unavailable_reason is not None:
            raise McpServiceUnavailable(unavailable_reason) from transport_failure
        raise _McpTransportClosed("MCP 通信失败，本地 HTTP 连接已关闭") from transport_failure


class _McpTransportClosed(RuntimeError):
    """原通信异常仍在 cause 中；此标记仅确认 SDK 与 HTTP client 已释放。"""


class McpServiceUnavailable(_McpTransportClosed):
    """受管服务已确认不可用，不能继续提供执行资格。"""


class McpPluginInstanceChanged(RuntimeError):
    """插件配置或运行实例在 Backend connection generation 中发生变化。"""


class McpServerRuntime:
    def __init__(
        self,
        *,
        server: McpServerConfig,
        generation: int,
        connection_ref: str,
        session_factory: McpSessionFactory,
        on_change: McpChangeNotifyCallback,
        on_failure: Callable[[McpServerRuntime, BaseException], None],
        scope: LifetimeScope,
        on_started: Callable[[McpServerRuntime], Awaitable[None]],
        on_preparing: Callable[[McpServerRuntime], Awaitable[None]],
        on_closed: Callable[[McpServerRuntime, bool], Awaitable[None]],
        service_route: McpServiceRouteDTO | None = None,
    ) -> None:
        self.server = server
        self.service_route = service_route
        self.generation = generation
        self.connection_ref = connection_ref
        self.scope = scope
        self.last_relist_error: str | None = None
        self.relist_sequence = 0
        self._session_factory = session_factory

        def changed() -> None:
            # 候选尚未公开时也记录通知；发布不能把过期 relist 伪报为就绪。
            self.relist_sequence += 1
            on_change()

        self._on_change = changed
        self._on_failure = on_failure
        self._on_started = on_started
        self._on_preparing = on_preparing
        self._on_closed = on_closed
        self._session: McpServerSessionPort | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._closing = False
        self._failure: BaseException | None = None
        self._close_failed = False
        self._task: asyncio.Task[None] | None = None
        # scope 释放回调持有并排空原 task，不能在释放 task 中退出 SDK 上下文。
        scope.register(self.close, label=f"mcp-session:{server.server_id}:{generation}")

    @property
    def cleanup_failed(self) -> bool:
        return self._close_failed

    @property
    def running(self) -> bool:
        return self._session is not None and not self._closing and self._failure is None

    @property
    def authorization_required(self) -> bool:
        return self._failure is not None and is_authorization_required(self._failure)

    @property
    def unavailable_reason(self) -> str | None:
        return str(self._failure) if isinstance(self._failure, McpServiceUnavailable) else None

    @property
    def session(self) -> McpServerSessionPort:
        if not self.running or self._session is None:
            raise RuntimeError(
                f"MCP session 不可用: server_id={self.server.server_id}"
            ) from self._failure
        return self._session

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("MCP Server runtime 不允许重复启动")
        self._task = asyncio.create_task(
            self._serve(),
            name=f"mcp-session:{self.server.server_id}:{self.generation}",
        )
        try:
            await self._ready.wait()
        except asyncio.CancelledError as original:
            # 登记可能正在worker中写盘；取消入口须等原task关闭并提交终态。
            try:
                await run_cleanup_shielded(self.close)
            except BaseException as failure:
                raise original from failure
            if self._failure is not None:
                raise original from self._failure
            raise
        if self._failure is not None:
            raise self._failure
        if not self.running:
            raise RuntimeError(
                f"MCP session 启动完成前已关闭: server_id={self.server.server_id}"
            )

    async def _serve(self) -> None:
        startup_failure: Exception | None = None
        session_closed_verified = False
        session_entered = False
        try:
            await self._on_preparing(self)
            async with self._session_factory(self.server, self._on_change) as session:
                self._session = session
                session_entered = True
                try:
                    await self._on_started(self)
                except Exception as error:  # noqa: BLE001 - 原登记异常须在 SDK context 正常关闭后交回 owner。
                    # 让原 session context 正常退出，再把登记失败交回 owner；
                    # 否则 SDK 会把它当作清理异常重新包装。
                    startup_failure = error
                if startup_failure is None:
                    self._ready.set()
                    await self._stop.wait()
            session_closed_verified = True
            if startup_failure is not None:
                raise startup_failure
        except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 - task 边界必须向 owner 交付所有 SDK 生命周期失败
            session_closed_verified = session_closed_verified or isinstance(error, _McpTransportClosed)
            if startup_failure is not None and error is not startup_failure:
                self._close_failed = True
                error = BaseExceptionGroup(
                    "MCP session 启动登记与关闭均失败",
                    [startup_failure, error],
                )
            if not (self._closing and isinstance(error, asyncio.CancelledError)):
                # 失败传给 start、close 或 owner 的失效发布，绝不作为成功吞掉。
                self._failure = error
            self._close_failed = self._close_failed or (
                session_entered and not session_closed_verified
                and not isinstance(error, asyncio.CancelledError)
            )
            if self._ready.is_set() and not self._closing:
                self._on_failure(self, error)
        finally:
            self._session = None
            try:
                await self._on_closed(self, self._failure is None or session_closed_verified)
            except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 - 原task保存持久终态失败，交回start/close。
                self._close_failed = True
                self._failure = (
                    error
                    if self._failure is None
                    else BaseExceptionGroup(
                        "MCP session 与终态登记均失败",
                        [self._failure, error],
                    )
                )
                if self._ready.is_set() and not self._closing:
                    self._on_failure(self, self._failure)
            finally:
                self._ready.set()

    def request_close(self) -> None:
        """同一发布屏障内同步撤销准入，SDK 关闭仍由原 task 完成。"""
        if self._closing:
            return
        self._closing = True
        self._stop.set()
        # 初始化只中断一次；后续关闭入口等待同一 task，不能再次打断 SDK 清理。
        if self._task is not None and not self._ready.is_set():
            self._task.cancel()

    async def close(self) -> None:
        self.request_close()
        if self._task is not None:
            try:
                await asyncio.shield(self._task)
            except asyncio.CancelledError:
                if not self._task.cancelled():
                    raise
        if self._close_failed:
            # 启动失败已由 start 报出；正常运行后的关闭失败须交付释放 owner。
            raise RuntimeError(
                f"MCP session 生命周期失败: server_id={self.server.server_id}"
            ) from self._failure
