"""Terminal 领域 owner：创建与工具操作持有同一真实 lease。"""

from __future__ import annotations

from asyncio import timeout
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from backyard.terminal.v1.terminal_pb2 import TerminalReadCursor

from app.abstractions.terminal.execution_monitor import TerminalCommandSource
from app.abstractions.terminal.resources import (
    IndependentTerminalCommand,
    ManagedTerminalCommand,
    TerminalSnapshot,
    TerminalTransport,
    TerminalWorkingDirectories,
)
from app.abstractions.workspace_resources import (
    ResourceChanges,
    ResourceRequestNotDispatched,
    ResourceSessionAccess,
    ResourceThreadResolver,
    RetentionScope,
)
from app.core.execution_identity import (
    get_current_gateway_id,
    require_current_gateway_id,
)
from app.core.failures import mark_public_failure, report_failure
from app.core.resource_uri import (
    ResourceUriGrammarError,
    parse_resource_uri,
    resource_display_uri,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.services.business.terminal_resources.operations import (
    TerminalOperations,
    terminal_model_output,
)
from app.services.business.workspace_resources.creation import create_resource
from app.services.business.workspace_resources.facts import (
    STOPPED_STATUSES,
    index_resources,
    resource_projection,
    validate_runtime,
)
from app.services.business.workspace_resources.owner import (
    ResourceConflict,
    WorkspaceResourceOwner,
)
from app.services.business.workspace_resources.records import (
    OwnedResourceRecord,
    ThreadRef,
)
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths


class TerminalResourceOwner(WorkspaceResourceOwner):
    kind = "terminal"
    lease_kind = "terminal"
    _transport: TerminalTransport

    def command_source(self, terminal_id: str) -> TerminalCommandSource:
        source = self._require_owned_resource_record(terminal_id).command_source
        if source is None:
            raise ResourceConflict(f"终端命令缺少已登记的发起执行: {terminal_id}")
        return source

    def terminal_uri(self, terminal_id: str) -> str:
        return resource_display_uri(
            scope="workspace", scope_id=self.workspace_id, kind="terminal",
            tail_segments=(terminal_id,), gateway_authority=require_current_gateway_id("终端 URI"),
        )

    async def read_output_snapshot(self, terminal_id: str) -> str:
        """精确读取保留窗口，沿插件的纯文本投影，不消费 Thread 游标或完成通知。"""
        async with self.admit_resource_source(None, None, None):
            try:
                lock = self._resource_lock(terminal_id)
            except KeyError as error:
                raise FileNotFoundError(terminal_id) from error
            await self.recover((terminal_id,))
            async with lock:
                record = self._require_owned_resource_record(terminal_id)
                if record.status in {"deleted", "deleting"}:
                    raise FileNotFoundError(terminal_id)
                self._verified(record)
                result = await self._transport.read_terminal(terminal_id, cursor=None, observe_completion=False)
                terminal = result["terminal"]
                if not isinstance(terminal, dict) or terminal.get("terminal_id") != terminal_id:
                    raise ValueError("终端输出回执与目标资源不一致")
                validate_runtime(terminal, self.workspace_id)
                if terminal["transport_owner_revision"] != record.owner_revision or terminal.get("reconciliation_status") != "verified":
                    raise ResourceConflict("终端输出回执的版本或运行状态尚未核实")
                return terminal_model_output(result.get("output"), result)

    def tool_workdir(self, snapshot: TerminalSnapshot) -> TerminalSnapshot:
        relative = snapshot.get("cwd_relative")
        if not isinstance(relative, str):
            return snapshot
        path = Path(relative)
        if path.anchor or ".." in path.parts:
            # 外部 Shell 目录允许执行；列表查询不为其隐式登记 Gateway 文件根。
            return snapshot
        try:
            uri = resource_display_uri(
                scope="workspace", scope_id=self.workspace_id, kind="files",
                tail_segments=("root", *path.parts), gateway_authority=get_current_gateway_id(),
            )
        except ResourceUriGrammarError:
            # 原生 Shell 接受某些无法用文件 URI 表达的目录名。
            return snapshot
        return {**snapshot, "workdir_uri": uri}

    def __init__(
        self, *, file_paths: WorkspaceFilePaths,
        working_directories: TerminalWorkingDirectories | None,
        sessions: ResourceSessionAccess, threads: ResourceThreadResolver,
        transport: TerminalTransport, leases: ExternalResourceLeaseLedger,
        thread_release_fence: Callable[[str, str, int], bool],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        super().__init__(
            workspace_root=file_paths.workspace, workspace_id=file_paths.workspace_id,
            sessions=sessions, threads=threads, transport=transport, leases=leases,
            thread_release_fence=thread_release_fence, clock=clock,
        )
        self._file_paths = file_paths
        self._working_directories = working_directories
        self._foreground_commands: set[str] = set()
        self._readers: dict[str, dict[ThreadRef, TerminalReadCursor]] = {}

    async def _apply_resource_cleanup(
        self, matches: Callable[[ThreadRef], bool], *, holder_id: str, operation_id: str,
        action: Literal["release", "stop", "delete"] = "release",
    ) -> int:
        count = await super()._apply_resource_cleanup(
            matches, holder_id=holder_id, operation_id=operation_id, action=action,
        )
        # 只按 ID 使用的读者没有持久关联，仍须在卸载时释放续读位置。
        if action != "stop":
            for rid, readers in tuple(self._readers.items()):
                for reader in tuple(readers):
                    if matches(reader):
                        del readers[reader]
                if not readers:
                    del self._readers[rid]
        return count

    async def runtime_changes(self) -> AsyncIterator[ResourceChanges]:
        connected = False
        try:
            async with aclosing(self._transport.changes()) as changes:
                async for resource_ids in changes:
                    connected = True
                    self.notify_changed(resource_ids)
                    if resource_ids is not None:
                        # 前台工具会沿原游标读结果，后台扫描无需与它争用同一记录。
                        resource_ids = resource_ids.difference(self._foreground_commands)
                        if not resource_ids:
                            continue
                    yield resource_ids
        finally:
            # 只使真正断开的观察失效；停用或尚未建连的重试不是资源变化。
            if connected:
                self.notify_changed()

    async def set_appearance(
        self, resource_id: str, *, expected_revision: int, title: str | None, icon: str | None,
    ) -> TerminalSnapshot:
        async with timeout(30):
            async with self._resource_lock(resource_id):
                record = self._require_owned_resource_record(resource_id)
                if record.owner_revision != expected_revision or record.status in {"deleted", "deleting"}:
                    raise ResourceConflict("终端状态已改变，请刷新后修改外观")
                selected = frozenset({resource_id})
                runtime = index_resources(
                    await self._list_runtime_resources(selected), self.workspace_id, selected, self.kind,
                ).get(resource_id)
                if title is not None:
                    record.title = title
                if icon is not None:
                    record.terminal_icon = icon or None
                # 外观只由工作区目录持久化，PTY 和附加授权继续使用原版本。
                record.updated_at = self._now()
                await self._store.save(record)
                return resource_projection(record, runtime, self.kind)

    def _resolve_workdir(self, cwd: str | None) -> str:
        """目录 URI 复用固定文件 owner；原生 Shell 路径保持目标平台语义。"""
        uri_input = cwd if cwd and cwd.startswith("backyard://") else None
        try:
            if uri_input is not None:
                return str(self._file_paths.native(uri_input))
            # Shell 不施加普通文件树的私有目录/containment 限制；相对路径固定锚定工作区。
            requested = Path(cwd).expanduser() if cwd else self.workspace_root
            return str((requested if requested.is_absolute() else self.workspace_root / requested).resolve())
        except (OSError, RuntimeError) as error:
            # 三种输入共享原生失败出口，不能将 resolve 的路径写入 Job 等执行记录。
            label = f"Terminal 目录 URI 解析失败: uri={uri_input}" if uri_input is not None else (
                f"Terminal 工作目录解析失败: workspace_id={self.workspace_id}"
            )
            detail = f"{label}: stage=terminal_workdir, error={type(error).__name__}"
            if isinstance(error, OSError) and error.errno is not None:
                detail += f", errno={error.errno}"
            detail = report_failure(error, detail=detail)
            raise mark_public_failure(ResourceRequestNotDispatched(detail), detail) from error

    async def create_terminal(
        self,
        *,
        session_id: str | None,
        thread_id: str | None = None,
        retention_scope: RetentionScope = "thread",
        title: str = "",
        agent_id: str | None = None,
        cwd: str | None = None,
        cols: int = 100,
        rows: int = 30,
        holder_id: str,
        operation_id: str,
        created_by_turn_id: str | None = None,
    ) -> TerminalSnapshot:
        if retention_scope not in {"thread", "workspace"}:
            raise ValueError(f"Terminal retention_scope 无效: {retention_scope}")
        async with self.operation(
            session_id=session_id,
            thread_id=thread_id,
            holder_id=holder_id,
            operation_id=operation_id,
            created_by_turn_id=created_by_turn_id,
        ) as operation:
            return await operation.create_terminal(
                retention_scope=retention_scope,
                title=title,
                agent_id=agent_id,
                cwd=cwd,
                cols=cols,
                rows=rows,
            )

    async def _create(
        self,
        *,
        operation: TerminalOperations,
        retention_scope: RetentionScope,
        title: str,
        agent_id: str | None,
        cwd: str | None,
        cols: int,
        rows: int,
        managed: ManagedTerminalCommand | None,
        independent: IndependentTerminalCommand | None,
    ) -> TerminalSnapshot:
        # 原生路径及目录 URI 都可能等待文件系统或同机 Gateway；原 holder 覆盖 worker 结算。
        # TODO(5.4)：原生 I/O 抢占与整个 operation／shutdown 期限仍须分别核实。
        resolved_cwd = await run_sync_shielded(self._resolve_workdir, cwd)

        async def prepare(record: OwnedResourceRecord) -> None:
            if managed is not None or independent is not None:
                self._foreground_commands.add(record.resource_id)
                operation._admission.callback(self._foreground_commands.discard, record.resource_id)
            if self._working_directories is not None:
                async with self._working_directories.admit_working_directory(Path(resolved_cwd)) as uri:
                    if uri is not None:
                        record.working_directory_uri = uri
                        await self._store.save(record)
                        attachment_id = parse_resource_uri(uri).tail_segments[0]

                        def acquire_directory() -> None:
                            self._leases.register(resource_id=attachment_id, kind="attachment_directory", lifetime_scope="workspace")
                            # 绑定持久终端身份，工具调用/Turn 收尾不能释放此占用。
                            self._leases.acquire_operation(
                                resource_id=attachment_id, holder_id=record.resource_id,
                                operation_id=record.resource_id, lease_id=self._directory_lease_id(record.resource_id, uri),
                                holder_session_id=record.source_thread.session_id if record.source_thread else None,
                                holder_thread_id=record.source_thread.thread_id if record.source_thread else None,
                            )

                        # 原目录holder与资源锁覆盖排队、写盘和取消结算，不先标为外部已派发。
                        await run_sync_shielded(acquire_directory)

        return await create_resource(
            self, operation=operation, retention_scope=retention_scope, title=title, prepare=prepare,
            command_source=operation.command_source() if managed is not None or independent is not None else None,
            create=lambda record: self._transport.create_terminal(
                terminal_id=record.resource_id, owner_revision=record.owner_revision,
                title=title, agent_id=agent_id, cwd=resolved_cwd, cols=cols, rows=rows,
                **({"managed": managed} if managed is not None else {}),
                **({"independent": independent} if independent is not None else {}),
            ),
        )

    @staticmethod
    def _directory_lease_id(terminal_id: str, uri: str) -> str:
        attachment_id = parse_resource_uri(uri).tail_segments[0]
        return f"{terminal_id}:working-directory:{attachment_id}"

    async def _sync_ledger(self, *records: OwnedResourceRecord) -> None:
        await super()._sync_ledger(*records)
        for record in records:
            if record.status == "deleted" and record.reconciliation_status == "verified":
                self._readers.pop(record.resource_id, None)
            if (record.working_directory_uri is not None and record.reconciliation_status == "verified"
                    and record.status in STOPPED_STATUSES):
                lease = self._leases.get_lease(self._directory_lease_id(record.resource_id, record.working_directory_uri))
                if lease is not None and lease.status in {"active", "reconcile_required"}:
                    await self._leases.settle(lease.lease_id)
                if self._working_directories is not None:
                    await self._working_directories.settle_working_directory(record.working_directory_uri)

    @asynccontextmanager
    async def operation(
        self,
        *,
        session_id: str | None,
        thread_id: str | None,
        holder_id: str,
        operation_id: str,
        created_by_turn_id: str | None = None,
        source_execution_id: str | None = None,
    ) -> AsyncIterator[TerminalOperations]:
        async with AsyncExitStack() as admission:
            ref = await admission.enter_async_context(self.admit_resource_source(session_id, thread_id, created_by_turn_id))
            async with TerminalOperations(
                self, ref, holder_id, operation_id, created_by_turn_id, admission=admission,
            ) as operations:
                operations.source_execution_id = source_execution_id
                yield operations

