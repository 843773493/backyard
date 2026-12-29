"""Terminal 领域 owner 与 PTY 传输进程之间的单一边界。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict

from backyard.terminal.v1.terminal_pb2 import TerminalReadCursor

from app.abstractions.workspace_resources import (
    ResourceChanges,
    ResourceRequestError,
    ResourceRequestNotDispatched,
    ResourceTransport,
)

TerminalSnapshot = dict[str, object]
TERMINAL_EXECUTION_CAPACITY_CODE = "terminal_workspace_execution_limit_exceeded"
TERMINAL_COMPLETION_GENERATION_CONFLICT = "terminal_completion_generation_conflict"
TERMINAL_INDEPENDENT_REJECTIONS = {
    "terminal_independent_platform_unsupported": "目标平台尚无独立后台命令运行设施。",
    "terminal_independent_service_unavailable": "目标需要可用的 systemd 用户管理器（254 或更新版本）和 GNU split。",
}


class IndependentTerminalCommand(TypedDict):
    command: str
    shell: str | None
    login: bool


class ManagedTerminalCommand(IndependentTerminalCommand):
    tty: bool
    finish_within_ms: NotRequired[int]


def completed_on_create(terminal: TerminalSnapshot) -> bool:
    """创建回执和断连后原 ID 清单共用同一份临时命令终态证明。"""
    return (
        terminal.get("status") == "deleted" and terminal.get("release_reason") == "completed_on_create"
        and terminal.get("reconciliation_status") == "verified" and terminal.get("last_command_status") == "completed"
        and type(terminal.get("last_command_exit_code")) is int
        and terminal.get("completion_observed_by_model") is True and bool(terminal.get("completion_event_id"))
    )


class TerminalPluginDisabled(ResourceRequestNotDispatched):
    """当前配置没有启用的 Terminal 绑定，本次请求未发出。"""


class TerminalCompletionSuperseded(ResourceRequestNotDispatched):
    """原命令的完成事件已失效，终端 owner 在修改状态前拒绝了操作。"""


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
        package_version: str | None = None, capacity_limit: int | None = None,
    ) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.response_body = response_body
        self.capacity_limit = capacity_limit
        message = f"终端管理器请求失败: method={method}, status={status}"
        if package_version is not None:
            message += f", package_version={package_version}"
        super().__init__(message + "；请查看工作区终端服务日志")

    @property
    def confirmed_capacity_limit(self) -> int | None:
        if self.operation_confirmed and isinstance(self.creation_receipt, dict) and self.creation_receipt.get("outcome") == "not_created":
            return self.capacity_limit
        return None

    independent_rejection: str | None = None


class TerminalTransport(ResourceTransport, Protocol):
    @property
    def request_timeout_seconds(self) -> float:
        """单次 Terminal 请求的传输总预算。"""
        ...

    def changes(self) -> AsyncIterator[ResourceChanges]:
        """连接就绪及资源状态改变时通知；正文仍从原 owner 读取。"""
        ...

    async def create_terminal(
        self, *, terminal_id: str, owner_revision: int, title: str, cwd: str,
        agent_id: str | None = None,
        cols: int = 100, rows: int = 30,
        managed: ManagedTerminalCommand | None = None,
        independent: IndependentTerminalCommand | None = None,
    ) -> TerminalSnapshot: ...

    async def read_terminal(
        self, terminal_id: str, *, cursor: TerminalReadCursor | None = None, observe_completion: bool = False,
    ) -> TerminalSnapshot: ...

    async def write_terminal(
        self, *, terminal_id: str, data: str, source: str = "agent",
    ) -> TerminalSnapshot: ...

    async def mark_terminal_backgrounded(
        self, terminal_id: str, *, source_execution_id: str | None,
    ) -> TerminalSnapshot: ...

    async def claim_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
    ) -> TerminalSnapshot: ...

    async def finish_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
        dispatched: bool,
    ) -> TerminalSnapshot: ...
