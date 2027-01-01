"""Browser owner 与 Playwright 运行事实的唯一边界。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Literal, Protocol

from app.abstractions.workspace_resources import (
    ResourceChanges,
    ResourceRequestError,
    ResourceRequestNotDispatched,
    ResourceSnapshot,
    ResourceTransport,
)

BrowserAction = Literal[
    "read", "navigate", "click", "hover", "type", "drag", "dialog", "screenshot", "run",
    "resource-policy", "freeze", "wake", "discard", "device-profile", "agent-lock", "recording", "open-html", "start", "close",
]
BROWSER_CAPACITY_CODES = frozenset({
    "browser_workspace_logical_limit_exceeded", "browser_checkpoint_workspace_quota_exceeded",
    "browser_creation_paused_memory_pressure",
})


class BrowserPluginDisabled(ResourceRequestNotDispatched):
    """当前工作区未绑定或已关闭 Browser 插件。"""


class BrowserRequestError(ResourceRequestError):
    def __init__(
        self,
        *,
        method: str,
        path: str,
        status: int,
        payload: object,
    ) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.payload = payload
        self.is_creation = method == "POST" and path in {"/api/browsers", "/api/browsers/network-v1"}
        if self.is_creation and isinstance(payload, dict):
            self.creation_receipt = payload.get("creation_receipt")
        self.code = payload.get("code") if isinstance(payload, dict) else None
        self.retryable = (
            payload.get("retryable") if isinstance(payload, dict) else None
        )
        self.recovery = (
            payload.get("recovery") if isinstance(payload, dict) else None
        )
        self.timeout_ms = (
            payload.get("timeout_ms") if isinstance(payload, dict) else None
        )
        error_message = payload.get("error") if isinstance(payload, dict) else None
        detail = (
            error_message
            if isinstance(error_message, str) and error_message
            else f"浏览器管理器请求失败: method={method}, path={path}, status={status}"
        )
        metadata = []
        if isinstance(self.code, str):
            metadata.append(f"code={self.code}")
        if isinstance(self.retryable, bool):
            metadata.append(f"retryable={'true' if self.retryable else 'false'}")
        if isinstance(self.recovery, str):
            metadata.append(f"recovery={self.recovery}")
        if metadata:
            detail = f"{detail} ({', '.join(metadata)})"
        super().__init__(detail)

    @property
    def confirmed_capacity_code(self) -> str | None:
        if (self.operation_confirmed and isinstance(self.code, str) and self.code in BROWSER_CAPACITY_CODES
                and isinstance(self.creation_receipt, dict) and self.creation_receipt.get("outcome") == "not_created"):
            return self.code
        return None

    @property
    def capacity_limit(self) -> int | None:
        if not isinstance(self.payload, dict):
            return None
        limit = self.payload.get("limit")
        return limit if type(limit) is int and limit > 0 else None


class BrowserTransport(ResourceTransport, Protocol):
    def changes(self) -> AsyncIterator[ResourceChanges]: ...

    def browser_network(self, profile: str | None) -> ResourceSnapshot | None: ...

    async def create_browser(
        self, *, browser_id: str, owner_revision: int, title: str, url: str,
        viewport: dict[str, int] | None = None, device_profile: str | None = None,
        device_orientation: str | None = None, persistent: bool = False, network: ResourceSnapshot | None = None,
    ) -> ResourceSnapshot: ...

    async def perform(
        self, browser_id: str, action: BrowserAction, payload: ResourceSnapshot,
        *, actor: str,
    ) -> ResourceSnapshot: ...
