"""持久连接意图及私有授权等待；网络与目录仍由唯一 MCP Owner 持有。"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal, TypedDict
from urllib.parse import parse_qs, urlparse

from backyard_plugin_sdk.failures import failure_message
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.abstractions.tool_selection import ToolSelectionReader
from app.core.failures import report_failure
from app.core.in_flight_read import start_in_flight_read
from app.domain.itemized.hashing import sha256_jcs
from app.protocol.gateway_http import EXECUTION_BOUND_MCP_SERVICE
from app.schemas.internal_v2.mcp import (
    McpAuthorizationDTO,
    McpConnectionOperationDTO,
    McpConnectionRequestDTO,
    McpServiceRouteDTO,
)
from app.services.infrastructure.events.event_channel_service import (
    EventChannelService,
    EventChannelSpec,
    channel_name,
)
from app.services.infrastructure.mcp.catalog_owner import (
    McpCatalogOwner,
    McpManagementSnapshot,
)
from app.services.infrastructure.mcp.extension_catalog import member_readiness
from app.services.infrastructure.mcp.oauth import McpOAuthProvider
from app.services.infrastructure.mcp.operation_store import McpConnectionOperationStore
from app.services.infrastructure.mcp.registrations import McpRegistrations
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore

_OPERATION_TIMEOUT_SECONDS = 300
_CANCEL_WAIT_SECONDS = 30
logger = logging.getLogger(__name__)
_ManagementBaseline = tuple[int, McpManagementSnapshot, list[McpConnectionOperationDTO]]


class McpConnectionSummary(TypedDict):
    connection_id: str
    server_id: str
    transport: Literal["plugin", "streamable_http"]
    registration_id: str
    display_name: str
    created_by: str
    persistent: bool
    available_actions: list[str]
    tool_count: int
    enabled: bool
    status: Literal["disabled", "ready", "failed", "authorization_required", "unavailable"]


@dataclass
class _Authorization:
    url: str = field(repr=False)
    state: str = field(repr=False)
    callback: asyncio.Future[tuple[str, str | None]] = field(repr=False)


class McpConnectionService:
    def __init__(
        self, *, owner: McpCatalogOwner, store: WorkspaceStateStore, workspace_id: str, selection: ToolSelectionReader,
    ) -> None:
        self._owner = owner
        self._store = McpConnectionOperationStore(store)
        self._workspace_root: Path = store.workspace_root
        self._workspace_id = workspace_id
        self.registrations = McpRegistrations(owner, self, selection)
        self._scope = LifetimeScope("mcp-connection-operations")
        self._tasks: dict[str, asyncio.Future[object]] = {}
        self._authorizations: dict[str, _Authorization] = {}
        self._changed = asyncio.Event()
        self._management = EventChannelService().ensure_channel(EventChannelSpec(
            name=channel_name("mcp.management", "workspace"), max_queue_size=64,
        ))
        self._stop_catalog_observer: Callable[[], None] | None = None
        self._baseline_reads: dict[int, asyncio.Task[_ManagementBaseline]] = {}
        self._started = False

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    def _configuration_ref(self, server_id: str, route: McpServiceRouteDTO | None = None) -> str:
        server = self._owner.server_configuration(server_id)
        payload = asdict(server)
        payload.pop("private_headers")
        if server.definition is not None:
            payload.pop("definition")
            payload["registration"] = server.registration.registration_id if server.registration else None
        if server.service is not None:
            payload["service"] = server.service.model_dump(mode="json")
        if route is not None:
            payload["service_route"] = route.model_dump(mode="json")
        if server.private_headers:
            payload["private_headers"] = [reference.model_dump(mode="json") for reference in server.private_headers]
        return sha256_jcs(payload)

    def _connection_id(self, server_id: str) -> str:
        return f"mcp-server:v1:{self._workspace_id}:{server_id}"

    def list_connections(self, server_id: str | None = None) -> list[McpConnectionSummary]:
        servers = self._owner.list_servers()
        if server_id is not None:
            self._owner.server_configuration(server_id)
            servers = [server for server in servers if server.server_id == server_id]
        return [McpConnectionSummary(
            connection_id=self._connection_id(server.server_id), server_id=server.server_id,
            transport=server.transport, enabled=server.enabled, status=server.status,
            registration_id=server.registration_id, display_name=server.display_name,
            created_by=server.created_by, persistent=server.persistent,
            available_actions=list(server.available_actions), tool_count=len(server.tools),
        ) for server in servers]

    def list_operations(self, server_ids: Iterable[str] | None = None) -> list[McpConnectionOperationDTO]:
        ids = self._owner.server_ids() if server_ids is None else server_ids
        return self._store.latest(self._connection_id(server_id) for server_id in sorted(ids))

    def _subscribe_catalog(self) -> Callable[[], None]:
        loop = asyncio.get_running_loop()
        lock = threading.Lock()
        scheduled = False
        closed = False
        visible = set(self._owner.server_ids())

        def publish() -> None:
            nonlocal scheduled, visible
            with lock:
                scheduled = False
                if closed:
                    return
            try:
                snapshot = self._owner.management_snapshot()
                current = {server.server_id for server in snapshot.servers}
                added = self.list_operations(current - visible) if current - visible else ()
            except Exception as error:  # noqa: BLE001 - 已提交目录的投影失败走原订阅补读。
                report_failure(error, detail="读取新纳入 MCP 目录的连接操作失败", diagnostic_logger=logger)
                self._management.publish(False)
            else:
                self._management.publish(snapshot)
                for operation in added:
                    self._management.publish(operation)
                visible = current

        def on_publication(_) -> None:
            nonlocal scheduled
            with lock:
                if not closed and not scheduled:
                    loop.call_soon_threadsafe(publish)
                    scheduled = True

        unsubscribe = self._owner.subscribe_publication(on_publication)

        def stop() -> None:
            nonlocal closed
            with lock:
                closed = True
            unsubscribe()

        return stop

    async def _management_baseline(self) -> _ManagementBaseline:
        if not self._started:
            raise RuntimeError("MCP 连接操作服务尚未启动或正在关闭")

        async def read() -> _ManagementBaseline:
            sequence = self._management.last_sequence
            catalog = self._owner.management_snapshot()
            return sequence, catalog, self.list_operations(server.server_id for server in catalog.servers)

        pending = start_in_flight_read(self._baseline_reads, self._management.last_sequence, read, name="mcp-management-baseline")
        return await asyncio.shield(pending)

    async def changes(self) -> AsyncIterator[McpManagementSnapshot | list[McpConnectionOperationDTO] | McpConnectionOperationDTO]:
        """先登记后读取基线；目录和连接分别交接已提交投影。"""
        subscription = self._management.subscribe(label="mcp-management")
        try:
            if self._stop_catalog_observer is None:
                self._stop_catalog_observer = self._subscribe_catalog()
            while True:
                baseline_sequence, catalog, operations = await self._management_baseline()
                yield catalog
                yield operations
                while True:
                    batch = tuple(item for item in (await subscription.next(), *subscription.pending())
                                  if item.sequence > baseline_sequence)
                    if any(item.gap or item.event is False for item in batch):
                        break
                    for item in batch:
                        if isinstance(item.event, McpManagementSnapshot):
                            if item.event == catalog:
                                continue
                            catalog = item.event
                        yield item.event
        finally:
            self._management.unsubscribe(subscription)
            if not self._management.subscriber_ids and self._stop_catalog_observer is not None:
                self._stop_catalog_observer()
                self._stop_catalog_observer = None

    def _operation_changed(self, operation: McpConnectionOperationDTO) -> None:
        self._changed.set()
        self._changed = asyncio.Event()
        if not self._management.subscriber_ids:
            return
        # 迟到的清理结果仍可按 operation_id 查证，不能覆盖同一连接新受理的意图。
        try:
            if operation.server_id not in self._owner.server_ids():
                return
            latest = self._store.latest((operation.connection_id,))
        except Exception as error:  # noqa: BLE001 - 已提交操作仍可按原身份查询。
            report_failure(error, detail="读取 MCP 连接操作观察投影失败", diagnostic_logger=logger)
            self._management.publish(False)
        else:
            if latest and latest[0].operation_id == operation.operation_id:
                self._management.publish(latest[0])

    def _record_cleanup_failure(self, operation_id: str, error_code: str, *, error_message: str | None = None) -> None:
        operation = self._store.record_cleanup_failure(operation_id, error_code, error_message=error_message)
        self._operation_changed(operation)

    def start(self) -> None:
        """只对账遗留操作；不恢复旧 socket，不自动重放授权交换。"""
        if self._started or self._scope.is_closed:
            raise RuntimeError("MCP 连接操作服务不允许重复启动")
        ready = {server.server_id for server in self._owner.list_servers() if server.status == "ready"}
        for operation in self._store.active():
            if operation.deadline <= time.time():
                status, code = "expired", "deadline_exceeded"
            else:
                try:
                    verified = (operation.action == "connect" and operation.server_id in ready
                                and self._store.configuration_ref(operation.operation_id) == self._configuration_ref(operation.server_id))
                except LookupError:
                    verified = False
                status, code = ("succeeded", None) if verified else ("failed", "process_restarted_unconfirmed")
            self._advance(operation.operation_id, status=status, stage="reconcile", error_code=code)
        self._started = True

    async def close(self) -> None:
        self._started = False
        pending = tuple(self._baseline_reads.values())
        for baseline in pending:
            baseline.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await self._scope.close()

    async def submit(self, request: McpConnectionRequestDTO) -> McpConnectionOperationDTO:
        if not self._started:
            raise RuntimeError("MCP 连接操作服务尚未启动或正在关闭")
        # 原意图重放先返回历史事实，不能因当前配置变化而另建操作。
        try:
            existing = self._store.get(request.operation_id)
        except LookupError:
            existing = None
        connection_id = self._connection_id(request.server_id)
        if existing is not None:
            if (existing.connection_id, existing.action) != (connection_id, request.action):
                raise ValueError("MCP operation_id 已被不同连接意图使用")
            if request.service_route and self._store.configuration_ref(request.operation_id) != self._configuration_ref(
                request.server_id, request.service_route,
            ):
                raise ValueError("MCP operation_id 已被不同 Gateway 连接使用")
            return existing
        for operation_id, task in self._tasks.items():
            operation = self._store.get(operation_id)
            if (operation.connection_id == connection_id and operation.terminal
                    and (not task.done() or (not task.cancelled() and task.exception() is not None))):
                raise PermissionError(
                    f"MCP 连接原操作的清理尚未完成: operation_id={operation_id}"
                )
        route = request.service_route
        if route is not None:
            service = self._owner.server_configuration(request.server_id).service
            if (request.action != "connect" or service is None or service.workspace_id is not None
                    or service.gateway_id == os.environ.get("BACKYARD_GATEWAY_ID")
                    or (service.package_id, service.plugin_id, service.service_id) != EXECUTION_BOUND_MCP_SERVICE):
                raise ValueError("仅跨端 Gateway 级电脑操作连接接受服务路由")
        configuration_ref = self._configuration_ref(request.server_id, route)
        if request.action == "disconnect":
            for active in self._store.active():
                if active.connection_id == connection_id and active.action == "connect":
                    await self.cancel(active.operation_id)
        operation, created = self._store.begin(
            operation_id=request.operation_id, connection_id=connection_id, server_id=request.server_id,
            action=request.action, configuration_ref=configuration_ref, deadline=time.time() + _OPERATION_TIMEOUT_SECONDS,
        )
        if created:
            self._operation_changed(operation)
            task = self._scope.start_task(
                partial(self._run, operation, route), label=operation.operation_id,
            )
            self._tasks[operation.operation_id] = task
            task.add_done_callback(partial(self._operation_finished, operation.operation_id))
        return operation

    def _operation_finished(self, operation_id: str, task: asyncio.Future[object]) -> None:
        # 清理失败仍由原 scope 持有并报告；保留 handle，防止同 Server 另开连接。
        if task.cancelled() or task.exception() is None:
            self._tasks.pop(operation_id, None)

    def _advance(self, operation_id: str, *, status: str, stage: str, error_code: str | None = None, error_message: str | None = None) -> McpConnectionOperationDTO:
        operation = self._store.advance(operation_id, status=status, stage=stage, error_code=error_code, error_message=error_message)
        self._operation_changed(operation)
        return operation

    def _admit(self, operation_id: str, route: McpServiceRouteDTO | None = None) -> None:
        operation = self._store.get(operation_id)
        if operation.terminal or operation.deadline <= time.time():
            raise PermissionError("MCP 连接操作已结束或过期")
        if self._configuration_ref(operation.server_id, route) != self._store.configuration_ref(operation_id):
            raise PermissionError("MCP 连接操作的配置已改变")

    async def _redirect(self, operation_id: str, url: str) -> None:
        self._admit(operation_id)
        values = parse_qs(urlparse(url).query)
        states = values.get("state", [])
        if len(states) != 1 or not states[0]:
            raise ValueError("MCP SDK 未提供唯一 OAuth state")
        self._owner.mark_authorization_required(self._store.get(operation_id).server_id)
        self._authorizations[operation_id] = _Authorization(url, states[0], asyncio.get_running_loop().create_future())
        self._advance(operation_id, status="waiting_user", stage="authorization")

    async def _callback(self, operation_id: str) -> tuple[str, str | None]:
        authorization = self._authorizations[operation_id]
        result = await authorization.callback
        self._admit(operation_id)
        self._advance(operation_id, status="verifying", stage="initialize")
        return result

    async def _run(self, operation: McpConnectionOperationDTO, route: McpServiceRouteDTO | None) -> None:
        identity = operation.operation_id
        remaining = max(0, operation.deadline - time.time())
        # 期限先撤销发布资格；SDK 清理可能仍在进行，不能继续显示有效授权等待。
        expiry = asyncio.get_running_loop().call_later(remaining, self._expire, identity)
        try:
            async with asyncio.timeout(remaining):
                self._admit(identity, route)
                if operation.action == "connect":
                    server = self._owner.server_configuration(operation.server_id)
                    # 普通重连复用原 owner 已绑定的安装及凭据依赖；只有 OAuth 需要本次交互回调。
                    factory = None
                    if server.oauth is not None:
                        provider = McpOAuthProvider(
                            server=server, workspace_root=self._workspace_root,
                            redirect_handler=partial(self._redirect, identity), callback_handler=partial(self._callback, identity),
                        )
                        factory = self._owner.oauth_session_factory(provider)
                    self._advance(identity, status="verifying", stage="initialize")
                    def catalog_ready() -> None:
                        self._advance(identity, status="verifying", stage="catalog")
                    await self._owner.connect_server(
                        operation.server_id, admit=partial(self._admit, identity, route), session_factory=factory,
                        service_route=route,
                        on_initialized=catalog_ready,
                    )
                else:
                    self._advance(identity, status="verifying", stage="disconnect")
                    await self._owner.disconnect_server(operation.server_id, admit=partial(self._admit, identity))
                self._advance(identity, status="succeeded", stage="complete")
        except (TimeoutError, asyncio.CancelledError) as error:
            current = self._store.get(identity)
            cancelled = isinstance(error, asyncio.CancelledError)
            self._advance(identity, status="cancelled" if cancelled else "expired", stage=current.stage,
                error_code="operation_cancelled" if cancelled else "deadline_exceeded")
            # 原 owner 用取消的 cause 交付清理失败；asyncio.timeout 会再包一层。
            cancellation = error if cancelled else error.__cause__
            if isinstance(cancellation, asyncio.CancelledError) and cancellation.__cause__ is not None:
                self._record_cleanup_failure(identity, type(cancellation.__cause__).__name__,
                                             error_message=failure_message(cancellation.__cause__))
                raise RuntimeError("MCP 连接操作清理未完成，请检查该操作状态") from error
            if cancelled:
                raise
        except Exception as error:  # noqa: BLE001 - 原操作保留安全原因；OAuth 私有正文由原授权边界排除。
            current = self._store.get(identity)
            if current.status in {"cancelled", "expired"}:
                self._record_cleanup_failure(identity, type(error).__name__, error_message=failure_message(error))
                raise RuntimeError("MCP 连接操作清理未完成，请检查该操作状态") from None
            self._advance(identity, status="failed", stage=current.stage, error_code=type(error).__name__,
                          error_message=failure_message(error))
        finally:
            expiry.cancel()
            self._authorizations.pop(identity, None)

    def _expire(self, operation_id: str) -> None:
        current = self._store.get(operation_id)
        self._advance(operation_id, status="expired", stage=current.stage, error_code="deadline_exceeded")

    async def status(self, operation_id: str, *, wait_timeout_ms: int = 0) -> McpConnectionOperationDTO:
        if not 0 <= wait_timeout_ms <= 5000:
            raise ValueError("MCP status 短等待必须在 0–5000ms 内")
        changed = self._changed
        operation = self._store.get(operation_id)
        if wait_timeout_ms and not operation.terminal:
            try:
                async with asyncio.timeout(wait_timeout_ms / 1000):
                    await changed.wait()
            except TimeoutError:
                pass  # 状态查询到期只结束观察，不取消共享连接操作。
            operation = self._store.get(operation_id)
        return operation

    async def wait_terminal(self, operation_id: str, *, deadline: float) -> McpConnectionOperationDTO:
        """只观察权威操作；先捕获通知再读状态，不轮询或延长原期限。"""
        while True:
            changed = self._changed
            operation = self._store.get(operation_id)
            remaining = min(deadline, operation.deadline) - time.time()
            if operation.terminal or remaining <= 0:
                return operation
            try:
                async with asyncio.timeout(remaining):
                    await changed.wait()
            except TimeoutError:
                return self._store.get(operation_id)

    def continuation_block_reason(self, operation_id: str, *, connection_id: str) -> str | None:
        """用原操作及当前发布目录核对继续资格。"""
        operation, configuration_ref, disconnected = self._store.continuation_operation(operation_id)
        if operation.connection_id != connection_id:
            raise RuntimeError("MCP 等待操作的连接归属改变")
        if operation.status != "succeeded" or operation.action != "connect":
            return f"operation_{operation.status}"
        if not any(server.server_id == operation.server_id and server.status == "ready"
                   for server in self._owner.list_servers()):
            return "connection_not_ready"
        if disconnected:
            return "connection_replaced"
        if configuration_ref != self._configuration_ref(operation.server_id, self._owner.connected_route(operation.server_id)):
            return "connection_configuration_changed"
        return None

    def continuation_catalog_member(self, server_id: str) -> tuple[str, str] | None:
        """只有已发布工具能证明模型冻结目录包含当前可执行连接。"""
        return next(((server_id, member.revision) for member in self._owner.binding_snapshot().members
                     if member.server_id == server_id and member_readiness(member) == "ready"), None)

    def authorization(self, operation_id: str) -> McpAuthorizationDTO:
        operation = self._store.get(operation_id)
        self._admit(operation.operation_id)
        authorization = self._authorizations.get(operation.operation_id)
        if authorization is None or operation.status != "waiting_user":
            raise ValueError("MCP 连接操作当前不接受用户授权")
        return McpAuthorizationDTO(authorization_url=authorization.url)

    def complete_authorization(self, operation_id: str, *, code: str, state: str) -> McpConnectionOperationDTO:
        operation = self._store.get(operation_id)
        self._admit(operation.operation_id)
        authorization = self._authorizations.get(operation.operation_id)
        if (authorization is None or operation.status != "waiting_user"
                or not secrets.compare_digest(authorization.state.encode(), state.encode())):
            raise ValueError("MCP 授权回调与当前操作不匹配")
        if authorization.callback.done():
            raise ValueError("MCP 授权回调已接收")
        authorization.callback.set_result((code, state))
        return operation

    async def cancel(self, operation_id: str) -> McpConnectionOperationDTO:
        operation = self._store.get(operation_id)
        task = self._tasks.get(operation.operation_id)
        if not operation.terminal:
            operation = self._advance(operation.operation_id, status="cancelled", stage=operation.stage, error_code="operation_cancelled")
            if task is not None:
                task.cancel()
        if task is not None:
            # 重复取消只观察同一原任务；不能再次打断 finally 中的 SDK 清理。
            # TODO(5.4)：同步回调阻塞事件循环的隔离仍归原 owner，本预算只限制异步观察。
            done, _ = await asyncio.wait((task,), timeout=_CANCEL_WAIT_SECONDS)
            if not done:
                self._record_cleanup_failure(operation.operation_id, "cleanup_wait_timeout")
                raise TimeoutError(
                    f"MCP 连接操作清理等待超过 30 秒: operation_id={operation.operation_id}"
                )
            if not task.cancelled() and (error := task.exception()) is not None:
                raise RuntimeError("MCP 连接操作取消后的清理未完成") from error
        return self._store.get(operation.operation_id)
