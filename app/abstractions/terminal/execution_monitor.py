from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from app.abstractions.workspace_resources import ResourceChanges


@dataclass(frozen=True, slots=True)
class TerminalCommandSource:
    """工作区与终端由外层记录绑定。只在接纳受管命令时冻结一次。"""

    session_id: str
    thread_id: str
    execution_id: str
    operation_id: str


class TerminalMonitorOperation(Protocol):
    async def claim_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
    ) -> dict[str, object]: ...

    async def finish_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
        dispatched: bool,
    ) -> dict[str, object]: ...


class TerminalExecutionMonitorClientProtocol(Protocol):
    def command_source(self, terminal_id: str) -> TerminalCommandSource: ...

    def terminal_uri(self, terminal_id: str) -> str: ...

    def runtime_changes(self) -> AsyncIterator[ResourceChanges]: ...

    def operation(
        self, *, session_id: str, thread_id: str, holder_id: str, operation_id: str, source_execution_id: str,
    ) -> AbstractAsyncContextManager[TerminalMonitorOperation]: ...

    async def list_resources(
        self,
        *,
        session_id: str | None = None,
        resource_ids: frozenset[str] | None = None,
        include_deleted: bool = False,
    ) -> list[dict[str, object]]: ...

__all__ = ["TerminalCommandSource", "TerminalExecutionMonitorClientProtocol"]
