"""一次受信 Browser 调用从创建到最终回执持有同一 operation lease。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.abstractions.browser_resources import BrowserAction, BrowserRequestError
from app.abstractions.workspace_resources import (
    ResourceRequestNotDispatched,
    ResourceSnapshot,
    RetentionScope,
)
from app.core.execution_identity import get_current_gateway_id
from app.core.resource_uri import resource_display_uri
from app.services.business.workspace_resources.facts import (
    observe_resource,
    resource_projection,
)
from app.services.business.workspace_resources.operations import (
    ResourceOperations,
    resource_operation_dispatch,
)
from app.services.business.workspace_resources.records import OwnedResourceRecord

if TYPE_CHECKING:
    from app.services.business.browser_resources.owner import BrowserResourceOwner


class BrowserOperations(ResourceOperations):
    _owner: BrowserResourceOwner
    activity_source: dict[str, str] | None = None

    network: ResourceSnapshot | None = None
    _network_selected = False

    def select_network(self, profile: str | None) -> None:
        self._assert_open()
        try:
            self.network = self._owner._transport.browser_network(profile)
        except ValueError as error:
            raise ResourceRequestNotDispatched(str(error)) from error
        self._network_selected = True

    async def create_browser(
        self, *, retention_scope: RetentionScope = "thread", title: str = "Agent browser",
        url: str, viewport: dict[str, int] | None = None,
        device_profile: str | None = None, device_orientation: str | None = None, persistent: bool = False,
    ) -> ResourceSnapshot:
        self._assert_open()
        if retention_scope not in {"thread", "workspace"}:
            raise ValueError(f"Browser 保留范围无效: {retention_scope}")
        if not self._network_selected:
            self.select_network(None)
        return await self._owner._create(
            operation=self, retention_scope=retention_scope, title=title, url=url,
            viewport=viewport, device_profile=device_profile, device_orientation=device_orientation, persistent=persistent,
        )

    async def list_resources(self, *, scope: RetentionScope = "thread", browser_id: str | None = None) -> list[ResourceSnapshot]:
        self._assert_open()
        assert self._thread is not None  # 工作区显式打开只接入创建；工具列表必须有 Thread。
        if browser_id is not None:
            matches = await self._owner.list_resources(resource_ids=frozenset({browser_id}))
            if not matches:
                raise ResourceRequestNotDispatched("浏览器不存在或已删除，请核对实例 URI")
            return matches
        if scope == "workspace":
            return await self._owner.list_resources()
        return await self._owner.list_resources(
            session_id=self._thread.session_id, thread_id=self._thread.thread_id,
        )

    async def reusable_browser(self) -> ResourceSnapshot | None:
        if not self._network_selected:
            self.select_network(None)
        expected = {key: self.network[key] for key in ("version", "profile", "revision")} if self.network else None
        candidates = (
            item for item in await self.list_resources()
            if item["creator_kind"] == "agent" and item["persistent"] is False
            and item["status"] == "running" and item["reconciliation_status"] == "verified"
            and not item.get("agent_access_locked") and item.get("active_page_id")
            and item.get("resource_state") != "discarded" and item.get("network_binding") == expected
        )
        return max(candidates, key=lambda item: (item["updated_at"], item["browser_id"]), default=None)

    async def perform(
        self, browser_id: str, action: BrowserAction, payload: ResourceSnapshot | None = None,
    ) -> ResourceSnapshot:
        async with self._resource(browser_id) as record:
            values = payload or {}
            if record.uses_persistent_browser_profile and self.activity_source is not None:
                values = {**values, "_admitted_browser_activity": self.activity_source}
            return await self.call_locked(
                self._owner, record, action, values,
                actor="agent", lease_id=self._lease_refs[browser_id], operation=self,
            )

    async def stop_browser(self, browser_id: str) -> ResourceSnapshot:
        async with self._resource(browser_id) as record:
            if record.retention_scope != "thread" or record.uses_persistent_browser_profile:
                raise ResourceRequestNotDispatched("未停止：只能停止同一工作区内 Thread 范围的普通浏览器；工作区资源请由用户管理")
            lease_id = self._lease_refs[browser_id]
            if any(lease.lease_id != lease_id for lease in self._owner._leases.leases_for_resource(browser_id)):
                raise ResourceRequestNotDispatched("未停止：浏览器有其它有效或待核实的操作；请等待或请用户查看")
            result = await self.call_locked(self._owner, record, "close", {"owner_revision": record.owner_revision},
                                            actor="agent", lease_id=lease_id, operation=self)
            return {"resource_id": browser_id, "status": result["browser"]["status"]}

    @staticmethod
    async def call_locked(
        owner: BrowserResourceOwner, record: OwnedResourceRecord,
        action: BrowserAction, payload: ResourceSnapshot, *, actor: str, lease_id: str,
        operation: ResourceOperations | None,
    ) -> ResourceSnapshot:
        failure: BrowserRequestError | None = None
        try:
            async with resource_operation_dispatch(owner, record, lease_id, operation=operation, single_request=True):
                try:
                    result = await owner._transport.perform(record.resource_id, action, payload, actor=actor)
                except BrowserRequestError as error:
                    receipt = error.payload
                    if not isinstance(receipt, dict) or receipt.get("operation_outcome") != "failed":
                        raise
                    failure = error
                    result = receipt
                # 成功与正式失败共用核验和提交；失败回执的校验/写盘错误也必须保护原占用。
                runtime = result.get("browser")
                if not isinstance(runtime, dict):
                    raise TypeError("Browser operation 缺少 Playwright 完整事实")
                if type(runtime.get("transport_owner_revision")) is not int or runtime["transport_owner_revision"] != record.owner_revision:
                    raise ValueError("Browser operation 回执版本与本次操作不一致")
                observe_resource(record, runtime, owner.kind)
                if failure is not None and record.reconciliation_status != "verified":
                    # 正式失败仍可能报告未核实的页面转换；保留其原HTTP错误和待核实占用。
                    raise failure
                owner._verified(record)
                if failure is None and action == "close" and record.status != "closed":
                    raise RuntimeError("Browser 停止回执没有已核实的关闭终态")
                await owner._store.save(record)
                await owner._sync_ledger(record)
                projected = {**result, "browser": resource_projection(record, runtime, owner.kind)}
                if failure is None and action == "screenshot":
                    projected["screenshot_uri"] = resource_display_uri(
                        scope="workspace", scope_id=owner.workspace_id, kind="browser-captures",
                        tail_segments=(f"{record.resource_id}-{result['screenshot_id']}.png",),
                        gateway_authority=get_current_gateway_id(),
                    )
        except BaseException as error:
            if failure is not None and error is not failure:
                raise error from failure
            raise
        if failure is not None:
            failure.operation_confirmed = True
            raise failure
        return projected
