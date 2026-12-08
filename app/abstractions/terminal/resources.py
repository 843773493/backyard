"""Terminal 领域 owner 与 PTY 传输进程之间的单一边界。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol

from app.abstractions.workspace_resources import (
    ResourceChanges,
    ResourceRequestError,
    ResourceRequestNotDispatched,
    ResourceTransport,
)

TerminalSnapshot = dict[str, object]


class TerminalPluginDisabled(ResourceRequestNotDispatched):
    """当前配置没有启用的 Terminal 绑定，本次请求未发出。"""


class TerminalWorkingDirectories(Protocol):
    def admit_working_directory(self, target: Path) -> AbstractAsyncContextManager[str | None]:
        """保护目录准入，直到调用方发布持久进程占用；返回受管目录 URI。"""
        ...

    async def settle_working_directory(self, reference: str) -> None:
        """原进程占用已核实结清，重试该目录的待处理工作副本。"""
        ...


class TerminalRequestError(ResourceRequestError):
    """PTY 服务的 HTTP 失败；响应正文只供诊断，不能投影为业务错误。"""

    def __init__(
        self, *, method: str, path: str, status: int, response_body: str,
        package_version: str | None = None,
    ) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.response_body = response_body
        message = f"终端管理器请求失败: method={method}, status={status}"
        if package_version is not None:
            message += f", package_version={package_version}"
        super().__init__(message + "；请查看工作区终端服务日志")


class TerminalTransport(ResourceTransport, Protocol):
    async def sync_owner_revision(
        self, resource_id: str, owner_revision: int, *, for_stop: bool,
        retained_associations: list[str | None] | None = None,
    ) -> None: ...

    async def list_resources(self, *, resource_ids: frozenset[str] | None = None) -> list[TerminalSnapshot]: ...

    def changes(self) -> AsyncIterator[ResourceChanges]:
        """连接就绪及资源状态改变时通知；正文仍从原 owner 读取。"""
        ...

    async def create_terminal(
        self, *, terminal_id: str, owner_revision: int, title: str, cwd: str,
        agent_id: str | None = None,
        cols: int = 100, rows: int = 30,
    ) -> TerminalSnapshot: ...

    async def read_terminal(self, terminal_id: str) -> TerminalSnapshot: ...

    async def write_terminal(
        self, *, terminal_id: str, data: str, source: str = "agent",
        command: str | None = None,
    ) -> TerminalSnapshot: ...

    async def mark_terminal_backgrounded(self, terminal_id: str) -> TerminalSnapshot: ...

    async def claim_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
    ) -> TerminalSnapshot: ...

    async def finish_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
        dispatched: bool,
    ) -> TerminalSnapshot: ...
