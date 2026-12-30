from __future__ import annotations

import asyncio
import base64
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import (
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    closing,
    nullcontext,
)
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from backyard_plugin_sdk.lifecycle import LifetimeScope
from pydantic import BaseModel, ConfigDict

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_context import ForkTargetAgentUnavailableError
from app.abstractions.state_conflict import (
    ClientStateConflictError,
    SessionArchiveConflictError,
)
from app.agents.graph_binding import DEEP_AGENT_GRAPH_BINDING
from app.core.exceptions import NotFoundError
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import require_current_gateway_id
from app.core.failures import failure_detail
from app.core.identifier import create_uuid_hex
from app.core.key_lock_pool import KeyLockPool
from app.core.phase_observer import observe_phase
from app.core.session_catalog_resolver import (
    SessionCatalogPathResolver,
    SessionCatalogSessionProjection,
)
from app.core.session_catalog_store import (
    SessionCatalogNode,
    SessionCreationPurpose,
    SessionCreationRecord,
)
from app.core.session_catalog_store.workspace_copy import CopyCatalogEntry
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import (
    SessionControlStore,
    ThreadCreationRecord,
    ThreadGraphBindingRecord,
)
from app.core.session_control_store.contracts import (
    ThreadSelection,
    ThreadSelectionChangedError,
)
from app.core.session_control_thread_catalog.activity import DirectoryActivity
from app.core.session_control_thread_catalog.deletion import committed_delete
from app.core.session_control_thread_catalog.directory import (
    DirectoryPendingError,
    read_directory_page,
    read_directory_states,
)
from app.core.session_control_thread_catalog.search import (
    ThreadCatalogRevisionChangedError,
    ThreadDirectoryScope,
    ThreadNameRow,
    read_thread_name_page,
)
from app.core.session_creation import ForkCompletionProof, SessionCreationService
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    OperationHolderGate,
    SessionDeletionPendingError,
    SessionLifecycleGate,
    SessionOperationLease,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.core.thread_creation import settle_thread_creations
from app.core.thread_residency_contracts import ThreadResidencySnapshot
from app.core.workspace_identity import validate_workspace_id
from app.domain.itemized.hashing import sha256_jcs
from app.domain.session_catalog import (
    SessionKind,
)
from app.schemas.internal_v2.common import CursorPage
from app.schemas.internal_v2.session import (
    ArchiveOperationDTO,
    ChildThreadListDTO,
    ChildThreadRuntimeDTO,
    ChildThreadSummaryDTO,
    SessionControlResultDTO,
    SessionCreatedDTO,
    SessionCreateRequest,
    SessionDirectoryChangeDTO,
    SessionDTO,
    SessionForkBranchContext,
    SessionListResultDTO,
    ThreadActivityDTO,
    ThreadActivityStatus,
    ThreadArchiveRequest,
    ThreadArchiveResultDTO,
    ThreadSelectionDTO,
    ThreadSelectionUpdateRequest,
    TitleSource,
)
from app.schemas.internal_v2.trace import TraceEventDTO
from app.services.business.archive_stop import wait_for_archive_stop
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.infrastructure.session_trace.trace_cursor import (
    bind_trace_cursor,
    unbind_trace_cursor,
)
from app.services.mapping.thread_deletion import thread_delete_result
from app.services.mapping.trace_event_mapper import trace_event_to_dto

if TYPE_CHECKING:
    from app.services.business.thread_idle_compaction import ThreadIdleCompaction
    from app.services.orchestration.thread_recovery import ThreadRecovery


class _ChildThreadCursor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    gateway_id: str
    workspace_id: str
    session_id: str
    session_revision: int
    directory_revision: int
    sort_at: str
    thread_id: str


class SessionService:
    DEFAULT_SESSION_TITLES: ClassVar[set[str]] = {"", "新会话", "未命名"}

    def __init__(
        self,
        *,
        config_service: ConfigService,
        trace_event_store: TraceEventStore,
        workspace_id: str,
        path_resolver: SessionCatalogPathResolver,
        creation_service: SessionCreationService,
        thread_recovery: ThreadRecovery | None = None,
    ):
        self._recovery = thread_recovery
        self._workspace_id = validate_workspace_id(workspace_id)
        self._config_service = config_service
        self._trace_event_store = trace_event_store
        self._path_resolver = path_resolver
        self._creation_service = creation_service
        self._navigation_topology_gate = NavigationTopologyGate(
            path_resolver.sessions_root
        )
        self._session_lifecycle_gate = SessionLifecycleGate(path_resolver.sessions_root)
        self.message_stream_retirement_holder = OperationHolderGate(
            path_resolver.sessions_root, namespace="message_stream_retirement",
        )
        self._path_resolver.initialize()
        self._job_service: JobServiceProtocol | None = None
        self._idle: ThreadIdleCompaction | None = None
        self._archive_stop: Callable[[str, str | None], Awaitable[None]] | None = None
        self._archive_fork_abort: Callable[[str, ThreadCreationRecord], Awaitable[bool]] | None = None
        self._thread_archives = LifetimeScope(f"thread-archives:{workspace_id}")
        self._thread_archive_tasks: set[tuple[str, int]] = set()
        self._creation_operations = KeyLockPool()
        self._change_listeners: list[Callable[[str, str], None]] = []

    def latest_session_archive_sequence(self, session_id: str) -> int:
        return self._path_resolver.catalog_store.latest_session_archive_sequence(session_id)

    @property
    def path_resolver(self) -> SessionCatalogPathResolver:
        return self._path_resolver

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    def register_change_listener(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        self._change_listeners.append(listener)
        return lambda: self._change_listeners.remove(listener)

    def bind_job_service(self, job_service: JobServiceProtocol) -> None:
        self._job_service = job_service

    def bind_idle_compaction(self, idle: ThreadIdleCompaction) -> None:
        self._idle = idle

    def bind_archive_stop(
        self, stop: Callable[[str, str | None], Awaitable[None]],
        fork_abort: Callable[[str, ThreadCreationRecord], Awaitable[bool]],
    ) -> None:
        self._archive_stop = stop
        self._archive_fork_abort = fork_abort

    async def settle_thread_creations(self, session_id: str, thread_id: str | None, *, reason: str) -> None:
        session_dir = self._path_resolver.resolve_session_node(session_id)
        with closing(SessionControlStore(session_dir / CONTROL_DATABASE_NAME)) as control:
            await settle_thread_creations(
                control=control, session_id=session_id, session_dir=session_dir,
                sessions_root=self._path_resolver.sessions_root, session_gate=self._session_lifecycle_gate,
                reason=reason, thread_id=thread_id, fork_abort=self._archive_fork_abort,
            )

    async def stop_for_archive(self, session_id: str, thread_id: str | None) -> None:
        if self._archive_stop is None:
            raise RuntimeError("归档未绑定会话停止 owner")
        async with self.session_write_admission(session_id):
            session_dir = self._path_resolver.resolve_session_node(session_id)
            with closing(SessionControlStore(session_dir / CONTROL_DATABASE_NAME)) as control:
                control.cancel_pending_initial_executions(thread_id)
        await self._archive_stop(session_id, thread_id)
        await self.settle_thread_creations(session_id, thread_id, reason="archive_in_progress")

    def _notify_changed(self, action: str, session_id: str) -> None:
        for listener in tuple(self._change_listeners):
            listener(action, session_id)

    def notify_session_archived(self, session_id: str) -> None:
        self._notify_changed("archive_session", session_id)

    @classmethod
    def _infer_created_title_source(
        cls,
        title: str | None,
    ) -> TitleSource:
        if (title or "").strip() in cls.DEFAULT_SESSION_TITLES:
            return "default"
        return "user"

    def _assert_workspace_binding(self, session: SessionDTO) -> None:
        if session.workspace_id != self._workspace_id:
            raise RuntimeError(
                "会话与当前工作区后端标识不一致: "
                f"session_id={session.session_id}, "
                f"session_workspace_id={session.workspace_id}, "
                f"backend_workspace_id={self._workspace_id}"
            )

    def assert_session_active(self, session_id: str) -> None:
        self._path_resolver.assert_session_active(session_id)

    def assert_new_work(
        self, session_id: str, thread_id: str | None = None,
    ) -> None:
        """持原写准入调用，避免归档在校验与持久接收之间提交。"""
        self._assert_archive_open(self._path_resolver.session_for_admission(session_id), thread_id)

    def _assert_archive_open(self, node: SessionCatalogNode, thread_id: str | None) -> None:
        session_id = node.node_id
        self._path_resolver.catalog_store.require_session_archive_open(session_id, node.archived_at, thread_id)
        if thread_id is not None:
            self._path_resolver.require_thread_archive_open(session_id, thread_id)

    @asynccontextmanager
    async def persistent_task_admission(
        self, targets: set[tuple[str, str]],
    ) -> AsyncIterator[None]:
        async with self._navigation_topology_gate.shared():
            for session_id, thread_id in sorted(targets):
                self.assert_new_work(session_id, thread_id)
            yield

    def assert_stop_scope_open(self, session_id: str, thread_id: str | None) -> None:
        self.assert_new_work(session_id, thread_id)
        if thread_id is None:
            path = self._path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
            with closing(SessionControlStore(path, read_only=True)) as control:
                protected = control.protected_child_thread()
            if protected is not None:
                child, archived = protected
                if archived:
                    raise SessionArchiveConflictError("thread_archived", session_id, child, "停止范围包含已归档的 Thread")
                raise SessionArchiveConflictError("archive_in_progress", session_id, child, "停止范围包含正在归档的 Thread")

    @asynccontextmanager
    async def archive_admission(self, session_id: str) -> AsyncIterator[None]:
        async with self._path_resolver.directory_write_admission(session_id):
            self.assert_session_active(session_id)
            yield

    @asynccontextmanager
    async def session_deletion_settlement(self, session_id: str) -> AsyncIterator[None]:
        """只有原停止参与者可在父节点也进入删除后结算已有工作。"""
        async with self._session_write_scope(session_id, allow_deleting=True):
            yield

    @asynccontextmanager
    async def session_read_admission(self, session_id: str) -> AsyncIterator[None]:
        """短 topology 准入后以 Session shared guard 保护全部读取句柄。"""
        async with AsyncExitStack() as admission:
            async with self._session_lifecycle_gate.admit(
                self._navigation_topology_gate, admission, session_id, exclusive=False,
            ):
                await run_sync_shielded(self.assert_session_active, session_id)
            yield

    @asynccontextmanager
    async def message_stream_retirement_admission(self, session_id: str) -> AsyncIterator[None]:
        """短时核对目录。清理期间由 Session 删除流程等待原 holder。"""
        async with self.message_stream_retirement_holder.lock_for(session_id):
            async with self.session_read_admission(session_id):
                pass
            yield

    @asynccontextmanager
    async def _session_write_scope(
        self, session_id: str, *, allow_deleting: bool = False,
    ) -> AsyncIterator[SessionCatalogNode]:
        """共同短锁序；active 准入和原租约结算在各自入口裁决。"""
        async with AsyncExitStack() as session_gate:
            async with self._session_lifecycle_gate.admit(
                self._navigation_topology_gate, session_gate, session_id, exclusive=True,
            ):
                node = await run_sync_shielded(
                    self._path_resolver.session_for_admission, session_id, allow_deleting=allow_deleting,
                )
            yield node

    @asynccontextmanager
    async def session_write_admission(
        self, session_id: str, *, new_operation: bool = False, thread_id: str | None = None,
    ) -> AsyncIterator[None]:
        """短写核定生命周期；精确 Thread 新工作同时核对持久归档准入。"""
        async with self._session_write_scope(session_id) as node:
            if thread_id is not None:
                self._assert_archive_open(node, thread_id)
            if new_operation and self._job_service is not None:
                self._job_service.assert_session_control_open(session_id)
            yield

    @asynccontextmanager
    async def session_lease_settlement(
        self, session_id: str, control: SessionControlStore, lease: SessionOperationLease,
    ) -> AsyncIterator[bool]:
        """持有原 operation holder 时结算原租约；返回是否仍可尝试 fresh binder。

        catalog deleting 允许原 claim/回执/终态落库；身份、hash、token 与本端
        fence 必须保持。调用方不得凭此创建新 Job，后者仍走 active 准入。
        """
        async with self._session_write_scope(session_id, allow_deleting=True) as node:
            expected_path = self._path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
            if control.database_path != expected_path:
                raise RuntimeError(f"原 lease 控制库不属于 Session: session_id={session_id}, path={control.database_path}")
            control.assert_lease_current(lease)
            if control.get_fence() != ("active", lease.captured_lifecycle_generation):
                raise RuntimeError(f"原 lease 的 Session fence 已失效: session_id={session_id}, lease_id={lease.lease_id}")
            yield node.state == "active"

    def _require_execution_open(self, session_id: str, thread_id: str) -> None:
        self.assert_new_work(session_id, thread_id)
        with self._path_resolver.read_session_control(session_id) as control:
            self._path_resolver.resolve_thread_node(session_id, thread_id, control=control)
            state, generation = control.get_fence()
            if state != "active":
                raise SessionDeletionPendingError(
                    f"session_deletion_pending: Session fence 已关闭: session_id={session_id}, generation={generation}"
                )

    @asynccontextmanager
    async def session_context_control_admission(
        self, session_id: str, thread_id: str, *, operation_id: str,
        payload: Mapping[str, object], recovery_ref: str,
    ) -> AsyncIterator[None]:
        """独立控制持久登记，已在图中接纳的请求沿用当前执行准入。"""
        if payload.get("kind") == "execution_request":
            execution = require_current_execution_admission(langgraph_thread_id=thread_id)
            if execution.session_id != session_id or execution.execution_id != payload.get("execution_id"):
                raise ValueError("模型请求与当前执行准入不一致")
            # 写入由原 Thread 的 Saver 串行提交。共享门允许并发展示读取，
            # 仍与删除、归档及独立控制互斥，准入时复核原 Thread。
            async with AsyncExitStack() as admission:
                async with self._session_lifecycle_gate.admit(
                    self._navigation_topology_gate, admission, session_id, exclusive=False,
                ):
                    await run_sync_shielded(self._require_execution_open, session_id, thread_id)
                yield
            return
        details = {
            "session_id": session_id, "thread_id": thread_id,
            "kind": payload.get("kind"), "recovery_ref": recovery_ref,
        }
        await observe_phase(operation_id, "context.control.before_admission", details=details)
        async with AsyncExitStack() as admission:
            if self._recovery is not None:
                admission.enter_context(self._recovery.writing(session_id, thread_id))
            lease: SessionOperationLease | None = None
            try:
                async with self._session_lifecycle_gate.admit(
                    self._navigation_topology_gate, admission, session_id, exclusive=True,
                ):
                    try:
                        self.assert_new_work(session_id, thread_id)
                        self._path_resolver.resolve_thread_node(session_id, thread_id)
                    except KeyError as error:
                        raise NotFoundError(
                            f"SessionThread 不存在: session_id={session_id}, thread_id={thread_id}"
                        ) from error
                    control = admission.enter_context(self._path_resolver.control_access.open(session_id))
                    fence_state, generation = control.get_fence()
                    if fence_state != "active":
                        raise SessionDeletionPendingError(
                            "session_deletion_pending: Session fence 已关闭，拒绝新控制操作: "
                            f"session_id={session_id}, generation={generation}"
                        )
                    lease = control.create_or_get_lease(
                        operation_kind="context_control",
                        operation_identity=f"context-control:{operation_id}",
                        preimage_hash=sha256_jcs({
                            "session_id": session_id, "thread_id": thread_id,
                            "operation_id": operation_id, "input": dict(payload),
                        }).rsplit(":", 1)[1],
                        expected_generation=generation,
                        recovery_ref=json.dumps({"thread_id": thread_id, "ref": recovery_ref}, ensure_ascii=False),
                    )
                    if lease.state == "active":
                        lease = control.mark_lease_settling(
                            lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                        )
                    if lease.state not in {"settling", "completed"}:
                        raise RuntimeError(
                            "context-control-recovery-failed: 原控制操作已经终结，拒绝重放: "
                            f"operation_id={operation_id}, state={lease.state}"
                        )
                # lease 已 durable 才释放 topology；本地 mutation 与结算仍由 Session gate 保护。
                await observe_phase(operation_id, "context.control.admitted", details={
                    **details,
                    "lease_id": lease.lease_id,
                    "captured_lifecycle_generation": lease.captured_lifecycle_generation,
                })
                yield
            except BaseException:
                # 释放 topology 时取消也必须结算已建立的 lease。
                if lease is not None and lease.state == "settling":
                    control.settle_lease(
                        lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                        outcome="failed",
                    )
                raise
            else:
                if lease.state == "settling":
                    control.settle_lease(
                        lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                        outcome="completed",
                    )
                await observe_phase(operation_id, "context.control.settled", details={
                    **details, "lease_id": lease.lease_id,
                    "captured_lifecycle_generation": lease.captured_lifecycle_generation,
                })

    def settle_abandoned_context_controls(self, session_id: str, thread_id: str | None = None) -> int:
        """调用者已持 Session exclusive；遗留短写不能有仍存活的 holder。"""
        count = 0
        with closing(SessionControlStore(
            self._path_resolver.resolve_session_node(session_id) / "session-control.sqlite",
        )) as control:
            for lease in control.pending_context_controls(thread_id, operation_prefix="context-control:"):
                lease = control.takeover_lease(
                    lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                )
                lease = control.mark_lease_settling(
                    lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                )
                # 这些短写不持网络/运行时资源。进程退出后不能盲重放 Skill
                # 或新 assembly；保留原 input hash 与失败 lease，由原 Job
                # 的恢复合同报告失败。删除随后只清理该 owner 的已有事实。
                control.settle_lease(
                    lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                    outcome="failed",
                )
                count += 1
        return count

    async def recover_context_controls(self, session_id: str, thread_id: str) -> int:
        """独占期间没有尚在提交的本地持有者，只结算当前 Thread 的短写。"""
        async with self._navigation_topology_gate.shared(), self._session_lifecycle_gate.exclusive(session_id):
            return await run_sync_shielded(self.settle_abandoned_context_controls, session_id, thread_id)

    async def get(self, session_id: str) -> SessionDTO:
        # 按 ID 的单节点查询（不触发全 catalog BFS）：单会话读取的工作量
        # 与目录规模无关。未登记会话的 KeyError 与其余缺失同样归为 NotFound。
        def read() -> SessionCatalogSessionProjection:
            try:
                node = self._path_resolver.get_node(session_id)
            except KeyError as error:
                raise NotFoundError(f"Session {session_id} not found") from error
            if not isinstance(node, SessionCatalogSessionProjection):
                raise NotFoundError(f"Session {session_id} not found")
            path = self._path_resolver.catalog_store.resolve_session_locator(
                f"sessions/{node.storage_relative_path}"
            )
            if not path.is_dir() or path.is_symlink():
                raise RuntimeError(
                    "会话物理目录缺失或不是普通目录，拒绝解析（fail closed）: "
                    f"session_id={session_id}"
                )
            if not (path / "session.json").is_file():
                raise NotFoundError(f"Session {session_id} not found")
            return node

        return self.project_catalog_session(await run_sync_shielded(read))

    async def activity_session_summary(self, session_id: str) -> SessionDTO | None:
        """活动只更新现有目录镜像，读取原 catalog 摘要，不打开历史或 manifest。"""
        try:
            node = await run_sync_shielded(self._path_resolver.require_active_session, session_id)
        except (NotFoundError, SessionDeletionPendingError):
            return None
        return self.project_catalog_session(node)

    def project_catalog_session(
        self,
        node: SessionCatalogSessionProjection,
    ) -> SessionDTO:
        """从同一次 catalog 行快照生成完整 DTO，不读取 manifest 或 creation history。"""
        session_id = node.node_id
        session = SessionDTO(
            session_id=session_id,
            workspace_id=node.workspace_id,
            resource_identity=session_resource_identity(node.workspace_id, session_id),
            uri=session_resource_uri(node.workspace_id, session_id),
            scope="workspace",
            title=node.name,
            title_source=node.title_source,
            node_revision=node.node_revision,
            archived_at=datetime.fromisoformat(node.archived_at) if node.archived_at else None,
            parent_session_id=node.parent_session_id,
            thread_id=node.main_thread_id,
            kind=node.session_kind,
            context_source_session_id=node.context_source_session_id,
            created_at=node.created_at,
            updated_at=node.updated_at,
        )
        self._assert_workspace_binding(session)
        return session

    async def resolve_thread(self, session_id: str, thread_id: str) -> str:
        await self.get(session_id)
        try:
            self._path_resolver.resolve_readable_thread_node(session_id, thread_id)
        except KeyError as error:
            raise NotFoundError(f"SessionThread {session_id}/{thread_id} not found") from error
        return thread_id

    async def resolve_main_thread(self, session_id: str) -> str:
        """解析 Session 的权威 main thread id（普通入口的唯一事实来源）。

        身份取自 catalog 冻结 ``main_thread_id``，缺指针或节点非 session
        时 fail closed；不得用 session_id 冒充 thread_id。
        """
        try:
            return self._path_resolver.main_thread_id(session_id)
        except KeyError as error:
            raise NotFoundError(f"Session {session_id} not found") from error

    async def thread_selection(self, session_id: str, thread_id: str) -> ThreadSelectionDTO:
        return await run_sync_shielded(self._read_thread_selection, session_id, thread_id)

    def _read_thread_selection(self, session_id: str, thread_id: str) -> ThreadSelectionDTO:
        resolver = self._path_resolver
        node = resolver.get_node(session_id)
        if not isinstance(node, SessionCatalogSessionProjection):
            raise NotFoundError(f"Session {session_id} not found")
        path = resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
        with closing(SessionControlStore(path, read_only=True)) as control, control.read_transaction():
            selected = self._thread_selection_state(node, thread_id, control)
        if self._idle is not None:
            selected.idle_timing_source = "fork" if self._idle.fork_timing(session_id, thread_id) is not None else "agent"
        return selected

    def _thread_selection_state(
        self, node: SessionCatalogSessionProjection, thread_id: str, control: SessionControlStore,
    ) -> ThreadSelectionDTO:
        selected = self._selection_dto(node.node_id, thread_id, control.get_thread_selection(thread_id))
        selected.session_node_revision = node.node_revision
        selected.thread_catalog_revision = control.get_thread_catalog_revision()
        selected.session_archived_at = datetime.fromisoformat(node.archived_at) if node.archived_at else None
        thread = control.thread_archive_state(thread_id)
        selected.display_title = thread["display_title"]
        archived_at = thread["archived_at"]
        selected.archived_at = datetime.fromisoformat(archived_at) if archived_at else None
        session_operation = self._path_resolver.catalog_store.session_archive_operation(node.node_id)
        if session_operation is not None:
            selected.session_archive_operation = self._archive_receipt(session_operation)
        thread_operation = control.thread_archive_operation(thread_id)
        if thread_operation is not None:
            selected.thread_archive_operation = self._archive_receipt(thread_operation)
        deletion = committed_delete(control, thread_id)
        if deletion is not None:
            selected.thread_delete_operation = thread_delete_result(node.node_id, deletion, observed_thread_id=thread_id)
        return selected

    @staticmethod
    def _archive_receipt(row: sqlite3.Row) -> ArchiveOperationDTO:
        return ArchiveOperationDTO.model_validate(dict(row))

    async def set_thread_archived(
        self, session_id: str, thread_id: str, payload: ThreadArchiveRequest, *,
        gateway_id: str, navigation_actor: str,
    ) -> ThreadArchiveResultDTO:
        identity = (gateway_id, navigation_actor, payload.operation_id)

        def write() -> tuple[ThreadArchiveResultDTO, int | None]:
            resolver = self._path_resolver
            node = resolver.get_node(session_id)
            if not isinstance(node, SessionCatalogSessionProjection):
                raise NotFoundError(f"Session {session_id} not found")
            path = resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
            with closing(SessionControlStore(path)) as control:
                existing = control.thread_archive_operation(thread_id, identity=identity)
                if existing is None:
                    if node.node_revision != payload.expected_session_node_revision:
                        raise SessionArchiveConflictError("stale_session_catalog", session_id, thread_id, "会话目录已更新")
                    resolver.resolve_thread_node(session_id, thread_id)
                    resolver.catalog_store.require_session_archive_open(session_id, node.archived_at, thread_id)
                    existing = control.begin_thread_archive(
                        session_id, thread_id, identity=identity, archived=payload.archived,
                        session_revision=payload.expected_session_node_revision,
                        thread_revision=payload.expected_thread_catalog_revision,
                    )
                    control.notify_thread_directory_change(path, affected=(thread_id,))
                elif (existing["archived"], existing["session_node_revision"], existing["thread_catalog_revision"]) != (
                    payload.archived, payload.expected_session_node_revision, payload.expected_thread_catalog_revision,
                ):
                    raise SessionArchiveConflictError("operation_conflict", session_id, thread_id, "同一归档操作的输入已变化")
                with control.read_transaction():
                    result = ThreadArchiveResultDTO(
                        selection=self._thread_selection_state(node, thread_id, control),
                        operation=self._archive_receipt(existing),
                    )
                return result, int(existing["sequence"]) if existing["state"] == "running" else None

        async def register() -> ThreadArchiveResultDTO:
            async with self.archive_admission(session_id):
                with self._recovery.writing(session_id, thread_id) if self._recovery is not None else nullcontext():
                    result, sequence = await run_sync_shielded(write)
                if sequence is not None:
                    self._schedule_thread_archive(session_id, thread_id, sequence)
                return result

        # 提交和启动停止归同一个任务；页面断线只取消请求的等待。
        task = asyncio.create_task(register())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    def _schedule_thread_archive(self, session_id: str, thread_id: str, sequence: int) -> None:
        key = (session_id, sequence)
        if key in self._thread_archive_tasks:
            return
        task = self._thread_archives.start_task(
            lambda: self._complete_thread_archive(session_id, thread_id, sequence),
            label=f"{session_id}/{thread_id}/{sequence}",
        )
        self._thread_archive_tasks.add(key)
        task.add_done_callback(lambda _: self._thread_archive_tasks.discard(key))

    def has_pending_work(self, session_id: str, thread_id: str) -> bool:
        with self._path_resolver.control_access.open(session_id, read_only=True) as control:
            archive = control.thread_archive_operation(thread_id)
            if archive is not None and archive["state"] == "running":
                return True
            return bool(control.pending_context_controls(
                thread_id, operation_prefix="context-control:", first_only=True,
            ))

    async def recover_thread_archive(self, session_id: str, thread_id: str) -> None:
        with self._path_resolver.control_access.open(session_id, read_only=True) as control:
            operation = control.thread_archive_operation(thread_id)
        if operation is not None and operation["state"] == "running":
            self._schedule_thread_archive(session_id, thread_id, operation["sequence"])

    async def close_thread_archives(self) -> None:
        await self._thread_archives.close()

    async def _complete_thread_archive(self, session_id: str, thread_id: str, sequence: int) -> None:
        async def write(state: str, error_detail: str | None = None) -> None:
            def commit() -> None:
                path = self._path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
                with closing(SessionControlStore(path)) as control:
                    control.update_thread_archive(sequence, state=state, error_detail=error_detail)
                SessionControlStore.notify_thread_directory_change(path, affected=(thread_id,))

            async with self.archive_admission(session_id):
                await run_sync_shielded(commit)

        async def note_waiting() -> None:
            await write("running", "停止未完成，正在等待资源和执行收尾")

        try:
            await wait_for_archive_stop(self.stop_for_archive(session_id, thread_id), note_waiting)
            await write("committed")
        except Exception as error:
            logging.getLogger(__name__).exception(
                "Thread 归档未完成: session_id=%s, thread_id=%s, sequence=%s", session_id, thread_id, sequence,
            )
            await write("rejected", str(error))
        else:
            self._notify_changed("archive_thread", session_id)
        finally:
            if self._recovery is not None:
                self._recovery.changed(session_id, thread_id)

    async def initial_main_thread_selection(self, session_id: str) -> ThreadSelection:
        record = await run_sync_shielded(
            self._path_resolver.catalog_store.get_published_creation_for_session, session_id,
        )
        return self._creation_selection(record)

    def fork_branch_context(self, session_id: str, thread_id: str) -> SessionForkBranchContext | None:
        """运行时读取目标创建意图中的分支说明，调用方已持有会话准入。"""
        resolver = self._path_resolver
        if resolver.main_thread_id(session_id) == thread_id:
            record = resolver.catalog_store.get_published_creation_for_session(session_id)
            intent = record.request_intent_json if record.purpose == "context_fork" else None
        else:
            database = resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
            with closing(SessionControlStore(database, read_only=True)) as control:
                intent = control.get_published_child_fork_intent(thread_id)
        if intent is None:
            return None
        branch_context = json.loads(intent)["request"].get("branch_context")
        return None if branch_context is None else SessionForkBranchContext.model_validate(branch_context)

    @staticmethod
    def _creation_selection(record: SessionCreationRecord) -> ThreadSelection:
        metadata = json.loads(record.session_metadata_json)
        return ThreadSelection(metadata["current_agent_id"], metadata["current_model_plan_id"])

    @staticmethod
    def _selection_dto(session_id: str, thread_id: str, selection: ThreadSelection) -> ThreadSelectionDTO:
        return ThreadSelectionDTO(
            session_id=session_id, thread_id=thread_id, agent_id=selection.agent_id,
            model_plan_id=selection.model_plan_id, revision=selection.revision,
            reasoning_effort=selection.reasoning_effort,
        )

    async def resolve_thread_input_selection(
        self, session_id: str, thread_id: str, *, expected_revision: int | None = None,
        agent_id: str | None = None, expected_agent_id: str | None = None,
    ) -> ThreadSelection:
        """执行首次受理读取一致的两个 ID；普通输入准入在提交前持有 Thread 锁。"""
        current = await run_sync_shielded(self._path_resolver.thread_selection, session_id, thread_id)
        if expected_revision is not None and expected_revision != current.revision:
            raise ThreadSelectionChangedError(
                f"Thread 的 Agent 或模型方案已变更: expected_revision={expected_revision}, revision={current.revision}"
            )
        if expected_agent_id is not None and current.agent_id != expected_agent_id:
            raise ThreadSelectionChangedError("唤醒来源的 Agent 已变化")
        config = self._config_service
        with config.publication_lock:
            return ThreadSelection(
                config.validate_agent_id(current.agent_id if agent_id is None else agent_id),
                config.validate_model_plan_id(current.model_plan_id),
                current.revision,
                current.reasoning_effort,
            )

    async def update_thread_selection(
        self, session_id: str, thread_id: str, payload: ThreadSelectionUpdateRequest,
    ) -> ThreadSelectionDTO:
        def write() -> ThreadSelectionDTO:
            resolver = self._path_resolver
            resolver.resolve_thread_node(session_id, thread_id)
            path = resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
            config = self._config_service
            with config.publication_lock, closing(SessionControlStore(path)) as control:
                current = control.get_thread_selection(thread_id)
                if current.revision != payload.expected_revision:
                    raise ThreadSelectionChangedError(
                        f"Thread 的 Agent 或模型方案已变更: expected_revision={payload.expected_revision}, "
                        f"revision={current.revision}"
                    )
                if payload.use_agent_idle_timing:
                    if self._idle is None:
                        raise RuntimeError("Thread 静默计时 owner 未装配")
                    self._idle.restore_agent_timing(session_id, thread_id)
                    SessionControlStore.notify_change(path, thread_id=thread_id)
                    return self._read_thread_selection(session_id, thread_id)
                agent_id = current.agent_id if payload.agent_id is None else config.validate_agent_id(payload.agent_id)
                model_plan_id = current.model_plan_id
                if payload.use_agent_default:
                    model_plan_id = config.get_workspace_default_model_plan_id(agent_id)
                elif payload.model_plan_id is not None:
                    model_plan_id = config.validate_model_plan_id(payload.model_plan_id)
                if payload.clear_reasoning_effort:
                    reasoning_effort = None
                elif "reasoning_effort" in payload.model_fields_set:
                    reasoning_effort = payload.reasoning_effort
                else:
                    reasoning_effort = current.reasoning_effort
                control.update_thread_selection(
                    thread_id, payload.expected_revision, agent_id=agent_id, model_plan_id=model_plan_id,
                    reasoning_effort=reasoning_effort,
                )
            return self._read_thread_selection(session_id, thread_id)

        if self._job_service is None:
            raise RuntimeError("SessionService 未绑定 JobService")
        async with self._job_service.thread_input_admission(session_id, thread_id), self.session_write_admission(session_id):
            await run_sync_shielded(self.assert_new_work, session_id, thread_id)
            return await run_sync_shielded(write)

    async def thread_selection_changes(
        self, session_id: str, thread_id: str,
    ) -> AsyncIterator[ThreadSelectionDTO]:
        path = self._path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
        async with aclosing(SessionControlStore.changes(path, thread_id=thread_id)) as changes:
            async for _ in changes:
                async with self.session_read_admission(session_id):
                    snapshot = await self.thread_selection(session_id, thread_id)
                yield snapshot

    async def list(
        self,
        workspace_id: str | None = None,
        skip: int = 0,
        limit: int = 100,
        cursor: str | None = None,
    ) -> SessionListResultDTO:
        """轻量成员索引确定排序与 cursor；同一读事务只加载当前页完整业务行。"""
        page_nodes, total, next_cursor, has_more = self._path_resolver.session_list_page(
            skip=skip, limit=limit, cursor=cursor
        )
        return SessionListResultDTO(
            items=[self.project_catalog_session(node) for node in page_nodes],
            total=total,
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def child_session_summary(
        self,
        session_id: str,
        *,
        limit: int,
    ) -> tuple[int, list[str], bool]:
        """读取有界的逻辑子会话摘要，不为诊断快照加载全部会话详情。"""
        await self.get(session_id)
        return self._path_resolver.child_session_summary(
            session_id,
            limit=limit,
        )

    def directory_position(self, session_id: str, directory: str) -> dict[str, str | int]:
        path = self._path_resolver.resolve_session_control_path(session_id)
        generation, revision = SessionControlStore.directory_position(path, directory)
        return {"generation": generation, "revision": revision}

    async def session_control_changes(self, session_id: str, *, directory: str) -> AsyncIterator[SessionDirectoryChangeDTO]:
        path = self._path_resolver.resolve_session_control_path(session_id)
        async with aclosing(SessionControlStore.directory_changes(path, directory)) as changes:
            async for generation, previous, revision, affected in changes:
                yield SessionDirectoryChangeDTO(
                    generation=generation, previous_revision=previous, revision=revision, resource_ids=affected,
                )

    async def list_child_threads(
        self, session_id: str, *, report_thread_id: str | None = None, thread_ids: list[str] | None = None,
        cursor: str | None = None, limit: int = 64,
        read_residency: Callable[[str, tuple[str, ...]], dict[str, ThreadResidencySnapshot]],
        waiting_for_user: Callable[[str, str, str], bool],
    ) -> ChildThreadListDTO:
        """一次读准入覆盖普通目录、精确补读和独立报告。水位取在所有业务读取之前。"""
        async with self.session_read_admission(session_id):
            session = await self.get(session_id)
            selected = (report_thread_id,) if report_thread_id else tuple(dict.fromkeys(thread_ids)) if thread_ids else None
            main = session.thread_id if not report_thread_id and (selected is None or session.thread_id in selected) else None
            previous = None
            if cursor is not None:
                try:
                    previous = _ChildThreadCursor.model_validate_json(base64.b64decode(
                        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True,
                    ))
                except ValueError as error:
                    raise RuntimeError("Thread 目录续点格式无效") from error
                if selected is not None or (previous.gateway_id, previous.workspace_id, previous.session_id,
                                            previous.session_revision) != (
                    require_current_gateway_id("子线程目录"), self.workspace_id, session_id, session.node_revision,
                ):
                    raise RuntimeError("stale_thread_directory_cursor: 来源或会话已变化，请重新读取")
            # 读事务不等写方。后端切换执行和跨库提交期间只重取受影响的页。
            for delay in (0.01, 0.03, 0.08, 0.2, None):
                try:
                    result = await run_sync_shielded(
                        self._read_child_thread_directory, session, main, selected, report_thread_id, previous, limit,
                    )
                    activities = [item.activity for item in result.items]
                    if result.main_activity is not None:
                        activities.append(result.main_activity)
                    for activity in activities:
                        if activity.status != "running":
                            continue
                        active = self._job_service.active_thread_execution_admission(
                            session_id, activity.thread_id,
                        ) if self._job_service else None
                        if not active or (active.job_id, active.execution_id) != (activity.job_id, activity.execution_id):
                            raise DirectoryPendingError(f"Thread 运行状态待核实，请重试: {activity.thread_id}")
                        if waiting_for_user(session_id, activity.thread_id, active.job_id):
                            activity.status = "waiting_user"
                    break
                except DirectoryPendingError:
                    if delay is None:
                        raise
                    await asyncio.sleep(delay)
            thread_ids_in_view = tuple(item.thread_id for item in result.items)
            with self._path_resolver.thread_resolution_scope():
                self._path_resolver.resolve_thread_nodes(session_id, thread_ids_in_view)
                residency = read_residency(session_id, thread_ids_in_view)
            for item in result.items:
                snapshot = residency[item.thread_id]
                item.runtime = ChildThreadRuntimeDTO(
                    residency=snapshot.residency, cold_eligible=snapshot.cold_eligible,
                    execution_state=snapshot.execution_state, last_activity_at=snapshot.last_activity_at,
                    idle_deadline=snapshot.idle_deadline,
                    blockers=[{"kind": blocker.kind, "reason": blocker.reason} for blocker in snapshot.blockers],
                )
            return result

    @staticmethod
    def _activity(thread_id: str, state: DirectoryActivity, *, pending: bool = False) -> ThreadActivityDTO:
        status: ThreadActivityStatus
        if state.phase == "started":
            status = "running"
        elif state.paused:
            status = "paused"
        elif state.phase in ("claimed", "queued"):
            status = "queued"
        elif pending:
            status = "pending"
        elif state.outcome in ("completed", "completed_empty"):
            status = "completed"
        elif state.outcome in ("failed", "execution_lost"):
            status = "failed"
        elif state.outcome in ("interrupted", "cancelled"):
            status = state.outcome
        elif state.outcome is None:
            status = "idle"
        else:
            raise RuntimeError(f"Thread 本地轮次状态未结算: thread_id={thread_id}, outcome={state.outcome}")
        return ThreadActivityDTO(thread_id=thread_id, status=status, paused=state.paused,
                                 execution_id=state.execution_id, job_id=state.job_id)

    def _read_child_thread_directory(
        self, session: SessionDTO, main: str | None, selected: tuple[str, ...] | None, report_thread_id: str | None,
        previous: _ChildThreadCursor | None, limit: int,
    ) -> ChildThreadListDTO:
        session_id = session.session_id
        position = self.directory_position(session_id, "child_threads")
        with self._path_resolver.control_access.open(session_id, read_only=True) as control, control.read_transaction() as connection:
            page = read_directory_page(
                connection, selected=selected, report=report_thread_id is not None, limit=limit,
                after=(previous.sort_at, previous.thread_id) if previous else None,
                expected_revision=previous.directory_revision if previous else None,
            )
            if report_thread_id and not page.rows:
                raise NotFoundError({"session_id": session_id, "thread_id": report_thread_id})
            keys = tuple(row["thread_id"] for row in page.rows)
            by_id = {thread.thread_id: thread for thread in control.list_child_thread_rows(
                include_archived=report_thread_id is not None, thread_ids=keys,
            )}
            archive_operations = {
                row["thread_id"]: self._archive_receipt(row)
                for row in control.active_thread_archive_operations(keys) if row["state"] in {"running", "rejected"}
            } if not report_thread_id else {}
            intents = {intent.thread_id: intent for intent in control.list_initial_execution_intents(thread_ids=keys)}
            reports = {
                key: intent.execution_binding_id if (intent := intents.get(key)) and intent.state == "bound" else None
                for key in keys
            }
            if main:
                reports[main] = None
            states = read_directory_states(connection, reports)
        next_cursor = None
        if page.more:
            last = page.rows[-1]
            next_cursor = base64.urlsafe_b64encode(_ChildThreadCursor(
                gateway_id=require_current_gateway_id("子线程目录"), workspace_id=self.workspace_id,
                session_id=session_id, session_revision=session.node_revision, directory_revision=page.revision,
                sort_at=last["directory_sort_at"], thread_id=last["thread_id"],
            ).model_dump_json().encode()).decode().rstrip("=")
        items: list[ChildThreadSummaryDTO] = []
        for key in keys:
            thread = by_id[key]
            intent = intents.get(key)
            state = states[thread.thread_id]
            items.append(ChildThreadSummaryDTO(
                thread_id=thread.thread_id, created_at=thread.created_at, sort_at=state.accepted_at or thread.created_at,
                delegation_id=thread.delegation_id, subagent_type=thread.subagent_type, title=thread.title,
                admission_state=intent.state if intent else None,
                report_execution_id=intent.execution_binding_id if intent else None,
                report_status=state.report_outcome if reports[key] else None,
                report_turn_id=state.report_turn_id if reports[key] else None,
                activity=self._activity(thread.thread_id, state, pending=(
                    intent is not None and intent.state == "pending" and intent.initial_state == "running"
                )),
                archive_operation=archive_operations.get(thread.thread_id),
            ))
        return ChildThreadListDTO(
            parent_session_id=session_id, items=items, total=page.total, next_cursor=next_cursor, **position,
            main_activity=self._activity(main, states[main]) if main else None,
            removed_thread_ids=[key for key in selected or () if key not in reports],
        )

    async def thread_name_page(
        self, session_id: str, *, after_thread_id: str | None, limit: int,
        expected_revision: int | None,
    ) -> tuple[int, list[ThreadNameRow], bool]:
        """读取 main/durable child 名称；准入覆盖受保护 worker 的全部句柄。"""
        async with self.session_read_admission(session_id):
            return await run_sync_shielded(
                self._thread_name_page, session_id, after_thread_id, limit, expected_revision,
            )

    def _thread_name_page(
        self, session_id: str, after_thread_id: str | None, limit: int, expected_revision: int | None,
    ) -> tuple[int, list[ThreadNameRow], bool]:
        node = self._path_resolver.get_node(session_id)
        if not isinstance(node, SessionCatalogSessionProjection):
            raise NotFoundError({"session_id": session_id})
        database = self._path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
        with closing(SessionControlStore(database, read_only=True)) as control, control.read_transaction():
            control.verify_matches_catalog_main_thread(node.main_thread_id)
            revision = control.get_thread_catalog_revision()
            if expected_revision is not None and expected_revision != revision:
                raise ThreadCatalogRevisionChangedError(session_id, expected_revision, revision)
            if node.archived_at is not None:
                return revision, [], False
            rows, has_more = read_thread_name_page(control.connection, after_thread_id=after_thread_id, limit=limit)
        return revision, rows, has_more

    async def thread_directory_page(
        self, session_id: str, *, query: str, limit: int, scope: ThreadDirectoryScope,
        session_revision: int | None, thread_revision: int | None,
        after_thread_id: str | None, recent_thread_ids: tuple[str, ...],
    ) -> tuple[SessionCatalogSessionProjection, int, list[ThreadNameRow], list[ThreadNameRow], bool]:
        def read():
            node = self._path_resolver.get_node(session_id)
            if not isinstance(node, SessionCatalogSessionProjection):
                raise NotFoundError(f"Session {session_id} not found")
            if session_revision is not None and node.node_revision != session_revision:
                raise SessionArchiveConflictError("stale_session_catalog", session_id, None, "会话目录已更新，请重新查询")
            path = self._path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
            with closing(SessionControlStore(path, read_only=True)) as control, control.read_transaction():
                revision = control.get_thread_catalog_revision()
                if thread_revision is not None and revision != thread_revision:
                    raise ThreadCatalogRevisionChangedError(session_id, thread_revision, revision)
                if node.archived_at is not None and scope == "active":
                    return node, revision, [], [], False
                rows, has_more = read_thread_name_page(
                    control.connection, after_thread_id=after_thread_id, limit=limit,
                    scope=scope, query=query, main_title=node.name,
                )
                recent = []
                if not query and after_thread_id is None and scope == "active":
                    recent_ids = tuple(dict.fromkeys((node.main_thread_id, *recent_thread_ids)))
                    selected, _ = read_thread_name_page(
                        control.connection, after_thread_id=None, limit=len(recent_ids),
                        only_thread_ids=recent_ids, main_title=node.name,
                    )
                    by_id = {row.thread_id: row for row in selected}
                    recent = [by_id[thread_id] for thread_id in recent_ids if thread_id in by_id]
                return node, revision, rows, recent, has_more

        async with self.session_read_admission(session_id):
            return await run_sync_shielded(read)

    async def create(self, session: SessionCreateRequest) -> SessionCreatedDTO:
        operation_id = session.operation_id
        key = f"interactive:{sha256_jcs(operation_id).rsplit(':', 1)[1]}" if operation_id is not None else None
        return await self._create(
            title=session.title,
            title_source=self._infer_created_title_source(session.title),
            agent_id=session.agent_id,
            parent_node_id=session.folder_id,
            idempotency_key=key,
            request_intent=(
                session.model_dump(mode="json", exclude={"operation_id"})
                if key is not None else None
            ),
            first_message_naming=True,
        )

    async def prepare_context_fork(
        self,
        *,
        idempotency_key: str,
        title: str,
        agent_id: str,
        parent_session_id: str | None,
        context_source_session_id: str,
        parent_node_id: str | None = None,
        request_intent: dict[str, object] | None = None,
        fork_delivery_request_id: str | None = None,
    ) -> SessionCreationRecord:
        return await self._prepare_creation(
            idempotency_key=idempotency_key,
            title=title,
            title_source="auto",
            agent_id=agent_id,
            parent_session_id=parent_session_id,
            context_source_session_id=context_source_session_id,
            kind="context_fork",
            parent_node_id=parent_node_id,
            purpose="context_fork",
            request_intent=request_intent,
            fork_delivery_request_id=fork_delivery_request_id,
        )

    async def publish_prepared_context_fork(
        self,
        record: SessionCreationRecord,
        *,
        fork_completion: ForkCompletionProof,
        before_catalog_publish: Callable[[SessionCreationRecord], Awaitable[None]] | None = None,
        on_published: Callable[[SessionCreationRecord], Awaitable[None]] | None = None,
    ) -> SessionDTO:
        result = await self._creation_service.publish_prepared(
            record,
            fork_completion=fork_completion,
            before_catalog_publish=before_catalog_publish,
            on_published=on_published,
        )
        session = await self.get(result.session_id)
        self._notify_changed("create", result.session_id)
        return session

    async def abort_prepared_context_fork(
        self,
        record: SessionCreationRecord,
        reason: str,
        *,
        before_discard: Callable[[], Awaitable[None]] | None = None,
    ) -> SessionCreationRecord:
        return await self._creation_service.abort_prepared(record, reason, before_discard=before_discard)

    async def resume_prepared_context_creation(self, record: SessionCreationRecord) -> SessionCreationRecord:
        """用原 journal envelope 重入唯一 creation owner，不重新选择模型或读取当前配置。"""
        if record.purpose not in {"context_fork", "workspace_copy"} or record.request_intent_json is None:
            raise ValueError("上下文创建恢复缺少原 creation intent")
        return await self._creation_service.prepare(
            idempotency_key=record.session_creation_idempotency_key,
            title=record.display_name, title_source=record.title_source,
            parent_node_id=record.parent_node_id, graph_binding=record.graph_binding,
            session_metadata=json.loads(record.session_metadata_json), purpose=record.purpose,
            request_intent=json.loads(record.request_intent_json),
            fork_delivery_request_id=record.fork_delivery_request_id,
        )

    async def prepare_workspace_copy_session(
        self, entry: CopyCatalogEntry, *, request_intent: dict[str, object],
    ) -> SessionCreationRecord:
        return await self._prepare_creation(
            idempotency_key=entry.target_node_id, title=entry.display_name, title_source="user", agent_id=None,
            parent_node_id=entry.target_parent_id, purpose="workspace_copy", request_intent=request_intent,
        )

    async def publish_workspace_copy_session(
        self, record: SessionCreationRecord, *, verify: Callable[[Path], None],
        before_catalog_publish: Callable[[SessionCreationRecord], Awaitable[None]],
        on_published: Callable[[SessionCreationRecord], Awaitable[None]],
    ) -> None:
        result = await self._creation_service.publish_prepared(
            record, verify_workspace_copy=verify, before_catalog_publish=before_catalog_publish, on_published=on_published,
        )
        self._notify_changed("create", result.session_id)

    def list_preparing_creation_records(
        self,
        *,
        purpose: SessionCreationPurpose,
    ) -> list[SessionCreationRecord]:
        return self._creation_service.list_preparing_creation_records(
            purpose=purpose
        )

    async def _create(
        self,
        *,
        title: str | None,
        title_source: TitleSource,
        agent_id: str | None,
        parent_session_id: str | None = None,
        parent_node_id: str | None = None,
        idempotency_key: str | None = None,
        request_intent: dict[str, object] | None = None,
        first_message_naming: bool = False,
    ) -> SessionCreatedDTO:
        idempotency_key = idempotency_key or f"session-{create_uuid_hex()}"
        async with self._creation_operations.lock_for(idempotency_key):
            try:
                existing = await run_sync_shielded(self._path_resolver.catalog_store.get_creation_record, idempotency_key)
            except KeyError:
                existing = None
            if existing is not None:
                frozen_request = json.loads(existing.request_intent_json) if existing.request_intent_json is not None else None
                if (frozen_request != request_intent or existing.display_name != (title or "新会话")
                        or existing.parent_node_id != (parent_node_id or parent_session_id)
                        or (agent_id is not None and self._creation_selection(existing).agent_id != agent_id)):
                    raise ClientStateConflictError("同一会话创建操作对应不同请求")
                record = existing
            else:
                record = await self._prepare_creation(
                    idempotency_key=idempotency_key, title=title, title_source=title_source,
                    agent_id=agent_id, parent_session_id=parent_session_id,
                    parent_node_id=parent_node_id, request_intent=request_intent,
                    first_message_naming=first_message_naming,
                )
            try:
                result = await self._creation_service.publish_prepared(record)
            except RuntimeError as error:
                current = self._path_resolver.catalog_store.get_creation_record(idempotency_key)
                if current.state == "preparing":
                    await self._creation_service.abort_prepared(record, failure_detail(
                        error, stage=f"session-create-publish:{self._workspace_id}:{record.session_id}",
                        label="会话创建发布失败",
                    ))
                raise
            session = await self.get(result.session_id)
            if record.state != "published":
                self._notify_changed("create", result.session_id)
            return SessionCreatedDTO(
                **session.model_dump(),
                initial_thread_selection=self._selection_dto(
                    result.session_id, record.main_thread_id, self._creation_selection(record),
                ),
            )

    async def _prepare_creation(
        self,
        *,
        idempotency_key: str,
        title: str | None,
        title_source: TitleSource,
        agent_id: str | None,
        parent_session_id: str | None = None,
        context_source_session_id: str | None = None,
        kind: SessionKind = "normal",
        parent_node_id: str | None = None,
        purpose: SessionCreationPurpose = "normal",
        request_intent: dict[str, object] | None = None,
        fork_delivery_request_id: str | None = None,
        first_message_naming: bool = False,
    ) -> SessionCreationRecord:
        if self._config_service is None:
            raise RuntimeError("SessionService 未绑定 ConfigService")
        config_service = self._config_service
        with config_service.publication_lock:
            try:
                resolved_agent_id = config_service.resolve_new_session_agent_id(agent_id)
                model_plan_id = config_service.get_workspace_default_model_plan_id(resolved_agent_id)
            except ValueError as error:
                if kind == "context_fork":
                    raise ForkTargetAgentUnavailableError(
                        f"目标工作区无法使用 Agent {agent_id}，请选择已生效的 Agent。"
                    ) from error
                raise
        await self._validate_parent_session(
            session_id=idempotency_key,
            workspace_id=self._workspace_id,
            parent_session_id=parent_session_id,
        )

        resolved_parent_node_id = parent_node_id
        navigation_parent_session_id = (
            None if purpose == "workspace_copy" else self._path_resolver.nearest_session_ancestor(parent_node_id)
        )
        if parent_session_id is not None:
            if parent_node_id is None:
                resolved_parent_node_id = parent_session_id
                navigation_parent_session_id = parent_session_id
            elif navigation_parent_session_id != parent_session_id:
                raise ValueError(
                    "会话导航父节点与最近祖先会话不一致: "
                    f"parent_session_id={parent_session_id}, "
                    f"navigation_parent_session_id={navigation_parent_session_id}"
                )
        else:
            parent_session_id = navigation_parent_session_id

        resolved_title = title or "新会话"
        return await self._creation_service.prepare(
            idempotency_key=idempotency_key,
            title=resolved_title,
            title_source=title_source,
            parent_node_id=resolved_parent_node_id,
            purpose=purpose,
            graph_binding=ThreadGraphBindingRecord(
                *DEEP_AGENT_GRAPH_BINDING.selector_fields()
            ),
            request_intent=request_intent,
            fork_delivery_request_id=fork_delivery_request_id,
            session_metadata={
                "kind": kind,
                "delegation": None,
                "current_agent_id": resolved_agent_id,
                "current_model_plan_id": model_plan_id,
                "context_source_session_id": context_source_session_id,
                **({"first_message_naming": True} if first_message_naming else {}),
            },
        )

    async def _validate_parent_session(
        self,
        *,
        session_id: str,
        workspace_id: str,
        parent_session_id: str | None,
    ) -> None:
        if parent_session_id is None:
            return
        if parent_session_id == session_id:
            raise ValueError("会话不能绑定到自身")

        ancestor_id: str | None = parent_session_id
        visited: set[str] = set()
        while ancestor_id is not None:
            if ancestor_id == session_id:
                raise ValueError("会话绑定会形成循环父子关系")
            if ancestor_id in visited:
                raise RuntimeError(f"现有会话树包含循环关系: session_id={ancestor_id}")
            visited.add(ancestor_id)
            try:
                ancestor = await self.get(ancestor_id)
            except NotFoundError as exc:
                raise ValueError(f"父会话不存在: {ancestor_id}") from exc
            if ancestor.workspace_id != workspace_id:
                raise ValueError("父子会话必须属于同一个工作区")
            ancestor_id = ancestor.parent_session_id

    async def control(
        self, session_id: str, action: str, payload: dict[str, object] | None = None
    ) -> SessionControlResultDTO:
        await self.get(session_id)
        return SessionControlResultDTO(
            session_id=session_id, action=action, status="executed"
        )

    async def list_trace_events(
        self,
        session_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
        thread_id: str | None = None,
    ) -> CursorPage[TraceEventDTO]:
        await self.get(session_id)
        if thread_id is not None:
            await self.resolve_thread(session_id, thread_id)
        storage_cursor = unbind_trace_cursor(cursor, session_id=session_id, thread_id=thread_id, kind="page")
        page = await run_sync_shielded(
            self._trace_event_store.read_trace_page,
            session_id, cursor=storage_cursor, limit=limit, thread_id=thread_id,
        )
        owners = await run_sync_shielded(self._trace_event_store.event_threads, session_id, page.events)
        items = []
        for event in page.events:
            owner = owners[event.event_id]
            dto = trace_event_to_dto(event.model_dump(), session_id=session_id, thread_id=owner)
            if dto is not None:
                items.append(dto)
        return CursorPage(
            items=sorted(items, key=lambda item: item.timestamp),
            next_cursor=bind_trace_cursor(page.next_cursor, session_id=session_id, thread_id=thread_id, kind="page"),
            has_more=page.has_more,
        )

    async def ensure_trace_cursor(
        self, session_id: str, after_event_id: str | None, *, thread_id: str | None = None,
    ) -> None:
        await self.get(session_id)
        if thread_id is not None:
            await self.resolve_thread(session_id, thread_id)
        storage_cursor = unbind_trace_cursor(after_event_id, session_id=session_id, thread_id=thread_id, kind="stream")
        await run_sync_shielded(self._trace_event_store.ensure_cursor, session_id, storage_cursor)

    async def stream_trace_events(
        self, session_id: str, after_event_id: str | None = None, *, thread_id: str | None = None,
    ):
        await self.get(session_id)
        if thread_id is not None:
            await self.resolve_thread(session_id, thread_id)
        storage_cursor = unbind_trace_cursor(after_event_id, session_id=session_id, thread_id=thread_id, kind="stream")
        owners: dict[str, str] = {}
        async with aclosing(self._trace_event_store.stream_events(
            session_id, storage_cursor, thread_id=thread_id,
        )) as records:
            async for record in records:
                event = record.event
                owner = owners.get(event.job_id)
                if owner is None:
                    resolved = await run_sync_shielded(self._trace_event_store.event_threads, session_id, [event])
                    owner = resolved[event.event_id]
                    if len(owners) >= 256:
                        del owners[next(iter(owners))]
                    owners[event.job_id] = owner
                explicit = getattr(event.payload, "thread_id", owner)
                if explicit != owner:
                    raise RuntimeError(f"Trace Job 的 Thread 归属漂移: job_id={event.job_id}")
                dto = trace_event_to_dto(event.model_dump(), session_id=session_id, thread_id=owner)
                if dto is not None:
                    yield dto, bind_trace_cursor(record.cursor, session_id=session_id, thread_id=thread_id, kind="stream")
