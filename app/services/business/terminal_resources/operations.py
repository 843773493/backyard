"""一次受信工具调用持有的 Terminal operation lease 引用。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING

from backyard.terminal.v1.terminal_pb2 import TerminalReadCursor

from app.abstractions.terminal.resources import (
    IndependentTerminalCommand,
    ManagedTerminalCommand,
    TerminalSnapshot,
)
from app.abstractions.workspace_resources import (
    ResourceRequestNotDispatched,
    RetentionScope,
)
from app.services.business.workspace_resources.facts import (
    observe_resource,
    resource_projection,
)
from app.services.business.workspace_resources.operations import (
    OPERATION_ADMISSION_WAIT_SECONDS,
    ResourceOperations,
    resource_operation_dispatch,
)
from app.services.business.workspace_resources.records import OwnedResourceRecord

if TYPE_CHECKING:
    from app.services.business.terminal_resources.owner import TerminalResourceOwner


class TerminalOperations(ResourceOperations):
    _owner: TerminalResourceOwner
    source_execution_id: str | None = None

    async def create_terminal(
        self, *, retention_scope: RetentionScope, title: str,
        agent_id: str | None = None, cwd: str | None = None,
        cols: int = 100, rows: int = 30,
        managed: ManagedTerminalCommand | None = None,
        independent: IndependentTerminalCommand | None = None,
    ) -> TerminalSnapshot:
        self._assert_open()
        if retention_scope not in {"thread", "workspace"}:
            raise ValueError(f"Terminal 保留范围无效: {retention_scope}")
        if independent is not None and retention_scope != "workspace":
            raise ResourceRequestNotDispatched("独立后台命令必须使用工作区保留范围")
        if managed is not None and "finish_within_ms" in managed and (
            retention_scope != "thread" or managed["tty"] or self._thread is None
        ):
            raise ResourceRequestNotDispatched("只有来源 Thread 的临时管道命令可以在创建时回收")
        terminal = await self._owner._create(
            operation=self, retention_scope=retention_scope, title=title,
            agent_id=agent_id, cwd=cwd, cols=cols, rows=rows, managed=managed, independent=independent,
        )
        return self._owner.tool_workdir(terminal)

    async def get_resource(self, terminal_id: str) -> TerminalSnapshot:
        return self._owner.tool_workdir(await self._call(terminal_id, lambda: self._owner._transport.get_resource(terminal_id)))

    async def list_resources(self) -> list[TerminalSnapshot]:
        self._assert_open()
        assert self._thread is not None
        terminals = await self._owner.list_resources(
            session_id=self._thread.session_id, thread_id=self._thread.thread_id,
        )
        return [self._owner.tool_workdir(item) for item in terminals]

    async def read_terminal(
        self, terminal_id: str, *,
        observe_wait: Callable[[float], AbstractContextManager[None]] | None = None,
    ) -> TerminalSnapshot:
        transport = self._owner._transport
        # 一次读取可在等待窗口边界返回，准入和消费输出的请求各有原预算。
        registration = (
            observe_wait(OPERATION_ADMISSION_WAIT_SECONDS + transport.request_timeout_seconds)
            if observe_wait is not None else nullcontext()
        )
        with registration:
            async with self._resource(terminal_id) as record:
                assert self._thread is not None
                cursor = self._owner._readers.get(terminal_id, {}).get(self._thread)
                source = self._thread == record.source_thread
                result = await self._call_locked(record, lambda: transport.read_terminal(
                    terminal_id, cursor=cursor, observe_completion=source,
                ))
                sequence, state = result["sequence"], result["decoder_state"]
                if type(sequence) is not int or not isinstance(state, str):
                    raise ValueError("终端续读回执缺少有效游标")
                self._owner._readers.setdefault(terminal_id, {})[self._thread] = TerminalReadCursor(
                    sequence=sequence, decoder_state=state,
                )
                return {**result, "can_complete": source and self._thread in record.thread_associations}

    async def write_terminal(
        self, *, terminal_id: str, data: str, source: str = "agent",
    ) -> TerminalSnapshot:
        return await self._call(terminal_id, lambda: self._owner._transport.write_terminal(
            terminal_id=terminal_id, data=data, source=source,
        ))

    async def mark_terminal_backgrounded(self, terminal_id: str) -> TerminalSnapshot:
        # 先恢复后台观察，交接提交的通知可能早于 HTTP 回执。
        self._owner._foreground_commands.discard(terminal_id)
        return await self._call(terminal_id, lambda: self._owner._transport.mark_terminal_backgrounded(
            terminal_id, source_execution_id=self.source_execution_id,
        ), source_only=True)

    async def claim_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
    ) -> TerminalSnapshot:
        async with self._resource(terminal_id, source_only=True) as record:
            return await self._call_locked(record, lambda: self._owner._transport.claim_terminal_completion_notification(
                terminal_id, completion_event_id=completion_event_id,
                command_start_sequence=command_start_sequence,
            ))

    async def finish_terminal_completion_notification(
        self, terminal_id: str, *, completion_event_id: str, command_start_sequence: int,
        dispatched: bool,
    ) -> TerminalSnapshot:
        return await self._call(terminal_id, lambda: self._owner._transport.finish_terminal_completion_notification(
            terminal_id, completion_event_id=completion_event_id,
            command_start_sequence=command_start_sequence, dispatched=dispatched,
        ), source_only=True)

    async def kill_terminal(self, terminal_id: str, *, reason: str = "model_requested") -> TerminalSnapshot:
        if reason not in {"model_requested", "terminal_cancel"}:
            raise ValueError(f"终端停止原因无效: {reason}")
        async with self._resource(terminal_id) as record:
            result = await self._owner._command_record(
                record, "stop", record.owner_revision, self._thread,
                self._holder_id, self._operation_id, self._lease_refs[terminal_id],
                stop_reason=reason,
            )
        return {"killed": result["status"] != "running", "terminal": result}

    async def complete_terminal(self, terminal_id: str) -> TerminalSnapshot:
        """命令结束只回收来源 Thread 的临时执行；workspace 记录始终保留。"""
        async with self._resource(terminal_id, source_only=True) as record:
            if record.retention_scope == "workspace":
                return await self._call_locked(record, lambda: self._owner._transport.get_resource(terminal_id))
            if any(lease.lease_id != self._lease_refs[terminal_id]
                   for lease in self._owner._leases.leases_for_resource(terminal_id)):
                raise ResourceRequestNotDispatched("临时命令仍有其它 operation lease，不能回收")
            record.thread_associations = []
            return await self._owner._stop_or_delete(record, delete=True, lease_id=self._lease_refs[terminal_id])

    async def _call(
        self, terminal_id: str, call: Callable[[], Awaitable[TerminalSnapshot]], *, source_only: bool = False,
    ) -> TerminalSnapshot:
        async with self._resource(terminal_id, source_only=source_only) as record:
            return await self._call_locked(record, call)

    async def _call_locked(
        self, record: OwnedResourceRecord, call: Callable[[], Awaitable[TerminalSnapshot]],
    ) -> TerminalSnapshot:
        # 工作区命令完成与普通工具调用共用回执链；只有已核实终态才能结清受管cwd占用。
        async with resource_operation_dispatch(
            self._owner, record, self._lease_refs[record.resource_id], operation=self, single_request=True,
        ):
            result = await call()
            runtime = result.get("terminal", result)
            if not isinstance(runtime, dict):
                raise TypeError("Terminal operation 缺少 PTY 完整事实")
            if type(runtime.get("transport_owner_revision")) is not int or runtime["transport_owner_revision"] != record.owner_revision:
                raise ValueError("Terminal operation 回执版本与本次操作不一致")
            observe_resource(record, runtime, self._owner.kind)
            self._owner._verified(record)
            await self._owner._store.save(record)
            await self._owner._sync_ledger(record)
            projection = resource_projection(record, runtime, self._owner.kind)
            return {**result, "terminal": projection} if "terminal" in result else projection
