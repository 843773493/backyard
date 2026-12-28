"""Browser 领域 owner：来源、关联及工具执行统一由 Python 核定。"""

from __future__ import annotations

import asyncio
import logging
from asyncio import Lock, timeout
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress

from app.abstractions.browser_resources import (
    BrowserAction,
    BrowserPluginDisabled,
    BrowserTransport,
)
from app.abstractions.workspace_resources import (
    ResourceChanges,
    ResourceSnapshot,
    RetentionScope,
)
from app.core.exceptions import ForbiddenError
from app.core.filesystem import native_io_path
from app.schemas.internal_v2.workspace_resource import BrowserCapturePageDTO
from app.services.business.browser_resources.captures import (
    list_browser_captures,
    resolve_browser_capture,
)
from app.services.business.browser_resources.html_preview import PreviewSource
from app.services.business.browser_resources.operations import BrowserOperations
from app.services.business.workspace_resources.creation import create_resource
from app.services.business.workspace_resources.facts import (
    can_change_browser_policy,
    observe_resource,
    resource_projection,
)
from app.services.business.workspace_resources.operations import (
    OPERATION_ADMISSION_WAIT_SECONDS,
)
from app.services.business.workspace_resources.owner import (
    ResourceConflict,
    WorkspaceResourceOwner,
)
from app.services.business.workspace_resources.records import ThreadRef
from app.services.infrastructure.workspace_files.filesystem import PreparedFileDownload

logger = logging.getLogger(__name__)


class BrowserResourceOwner(WorkspaceResourceOwner):
    kind = "browser"
    lease_kind = "browser_context"
    # 仅已有资源的工具操作逐次在发送前持久化 dispatching，核实回执后才恢复 active。
    # 旧租约、创建和管理操作没有此身份，冷恢复不能据 active 推断它们未派发。
    guarded_tool_lease_prefix = "browser:action"
    _transport: BrowserTransport
    _runtime_observers = 0
    _runtime_changes_task: asyncio.Task[None] | None = None

    def capture_page(self, gateway_id: str, *, before: str | None, limit: int) -> BrowserCapturePageDTO:
        return list_browser_captures(self.workspace_root, self.workspace_id, gateway_id, before, limit)

    def capture_download(self, gateway_id: str, uri: str) -> PreparedFileDownload:
        return resolve_browser_capture(self.workspace_root, self.workspace_id, gateway_id, uri)

    def delete_capture(self, gateway_id: str, uri: str) -> None:
        capture = self.capture_download(gateway_id, uri)
        if capture.media_type == "image/png":
            raise ForbiddenError("工具截图由浏览器保留策略回收")
        native_io_path(capture.path).unlink()

    async def changes(self) -> AsyncIterator[ResourceChanges]:
        self._runtime_observers += 1
        if self._runtime_changes_task is None:
            self._runtime_changes_task = asyncio.create_task(self._watch_runtime())
        try:
            async with aclosing(super().changes()) as source:
                async for change in source:
                    yield change
        finally:
            self._runtime_observers -= 1
            if self._runtime_observers == 0:
                task, self._runtime_changes_task = self._runtime_changes_task, None
                assert task is not None
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def _watch_runtime(self) -> None:
        # 一条目标插件观察随 Backend 订阅者共享；重连只在确有观察者时进行。
        delay = 1
        while True:
            try:
                async with aclosing(self._transport.changes()) as source:
                    async for change in source:
                        delay = 1
                        self.notify_changed(change)
                raise ConnectionError("Browser 插件观察已结束")
            except BrowserPluginDisabled:
                # 插件关闭没有外部运行状态；显式配置变动后才可能重新接入。
                delay = 10
            except Exception:
                logger.warning("Browser 插件观察中断: workspace_id=%s", self.workspace_id, exc_info=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)

    async def open_persistent(self, *, holder_id: str, operation_id: str) -> ResourceSnapshot:
        # 首次创建与显式打开串行；已有资源的停止／删除仍由同一资源锁排他。
        async with self._resource_locks.setdefault("persistent-browser", Lock()):
            candidates = tuple(
                record.resource_id for record in self._store.all()
                if record.uses_persistent_browser_profile and (
                    record.status != "deleted" or record.reconciliation_status != "verified"
                )
            )
            if len(candidates) > 1:
                raise ResourceConflict("工作区有多个未结清的持久浏览器，拒绝选择资料")
            if candidates:
                resource_id, = candidates
                await self.recover((resource_id,))
                async with self._resource_lock(resource_id):
                    record = self._require_owned_resource_record(resource_id)
                    runtime = await self._transport.get_resource(resource_id)
                    observe_resource(record, runtime, self.kind)
                    await self._store.save(record)
                    await self._sync_ledger(record)
                    self._verified(record)
                    if record.status == "running":
                        return resource_projection(record, runtime, self.kind)
                    if record.status in {"closed", "failed"}:
                        async with self._management_lease(record, None, holder_id, operation_id) as lease_id:
                            result = await BrowserOperations.call_locked(
                                self, record, "start", {}, actor="user:http", lease_id=lease_id, operation=None,
                            )
                        return result["browser"]
                    if record.status != "deleted":
                        raise ResourceConflict("持久浏览器前次运行尚未核实停止")
            async with self.operation(
                session_id=None, thread_id=None, holder_id=holder_id, operation_id=operation_id,
            ) as operation:
                return await operation.create_browser(
                    retention_scope="workspace", title="Chromium", url="about:blank", persistent=True,
                )

    async def create_browser(
        self, *, session_id: str | None, holder_id: str, operation_id: str,
        thread_id: str | None = None, retention_scope: RetentionScope = "thread",
        title: str = "Browser", url: str = "about:blank",
        viewport: dict[str, int] | None = None, device_profile: str | None = None,
        device_orientation: str | None = None, created_by_turn_id: str | None = None,
    ) -> ResourceSnapshot:
        async with self.operation(
            session_id=session_id, thread_id=thread_id, holder_id=holder_id,
            operation_id=operation_id, created_by_turn_id=created_by_turn_id,
        ) as operation:
            return await operation.create_browser(
                retention_scope=retention_scope, title=title, url=url, viewport=viewport,
                device_profile=device_profile, device_orientation=device_orientation,
            )

    async def _create(
        self, *, operation: BrowserOperations, retention_scope: RetentionScope, title: str, url: str,
        viewport: dict[str, int] | None, device_profile: str | None,
        device_orientation: str | None, persistent: bool,
    ) -> ResourceSnapshot:
        return await create_resource(
            self, operation=operation, retention_scope=retention_scope, title=title, persistent_browser=persistent,
            create=lambda record: self._transport.create_browser(
                browser_id=record.resource_id, owner_revision=record.owner_revision,
                title=title, url=url, viewport=viewport, device_profile=device_profile,
                device_orientation=device_orientation,
                **({"persistent": True} if persistent else {}),
            ),
        )

    @asynccontextmanager
    async def operation(
        self, *, session_id: str | None, thread_id: str | None, holder_id: str,
        operation_id: str, created_by_turn_id: str | None = None,
        activity_source: dict[str, str] | None = None,
    ) -> AsyncIterator[BrowserOperations]:
        async with AsyncExitStack() as admission:
            ref = await admission.enter_async_context(self.admit_resource_source(session_id, thread_id, created_by_turn_id))
            await self.recover(())
            async with BrowserOperations(
                self, ref, holder_id, operation_id, created_by_turn_id, admission=admission,
            ) as operations:
                operations.activity_source = activity_source
                yield operations

    async def perform(
        self, resource_id: str, *, action: BrowserAction, payload: ResourceSnapshot,
        expected_revision: int, holder_id: str, operation_id: str,
        thread: ThreadRef | None = None,
        prepare_html: Callable[[], Awaitable[PreviewSource]] | None = None,
    ) -> ResourceSnapshot:
        # 准入共用一次预算；真实动作仍使用原传输期限，包括 run 的显式 timeoutMs。
        # TODO(5.4)：原生写盘和不合作取消须结算，准入预算不保证整个动作可强制终止。
        async with AsyncExitStack() as access:
            budget = timeout(OPERATION_ADMISSION_WAIT_SECONDS)
            try:
                async with budget:
                    if thread is not None:
                        await access.enter_async_context(self.admit_thread(thread.session_id, thread.thread_id))
                    await self.recover((resource_id,))
                    await access.enter_async_context(self._resource_lock(resource_id))
                    record = self._require_owned_resource_record(resource_id)
                    self._verified(record)
                    if record.owner_revision != expected_revision:
                        raise ResourceConflict("Browser 操作版本过期，请刷新资源")
                    if thread is None and record.retention_scope != "workspace":
                        raise ResourceConflict("临时 Browser 操作必须绑定有效关联 Thread")
                    if thread is not None and thread not in record.thread_associations:
                        raise ResourceConflict("Thread 尚未关联 Browser")
                    if action == "resource-policy":
                        if not can_change_browser_policy(record):
                            raise ResourceConflict("只有已核实运行且保留到工作区的普通浏览器可以设置后台运行")
                        if payload.get("policy") not in ("automatic", "keep_alive"):
                            raise ValueError("未知浏览器运行策略")
                    lease_id = await access.enter_async_context(
                        self._management_lease(record, thread, holder_id, operation_id),
                    )
            except TimeoutError as error:
                if not budget.expired():
                    raise
                raise TimeoutError(
                    "Browser 动作准入等待超过 30 秒: "
                    f"resource_id={resource_id}, action={action}, "
                    f"holder_id={holder_id}, operation_id={operation_id}；未派发本次动作"
                ) from error
            if action == "open-html":
                if prepare_html is None:
                    raise ValueError("未提供工作区 HTML 预览来源")
                payload = {
                    **{key: payload[key] for key in ("tab_id", "runtime_generation") if key in payload},
                    **(await prepare_html()).transport_payload(),
                }
            return await BrowserOperations.call_locked(
                self, record, action, payload, actor="user:http", lease_id=lease_id, operation=None,
            )

    def assert_preview_revision(self, resource_id: str, revision: int) -> None:
        # 回调位于原导航的 resource lock 内；只读取该 owner 已发布的版本，不重入操作准入。
        record = self._store.get(resource_id)
        if record is None or record.owner_revision != revision or record.status != "running":
            raise ForbiddenError("浏览器 HTML 预览授权已撤销")
