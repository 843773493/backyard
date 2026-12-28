"""SessionCatalogPathResolver —— 新模型（SQLite catalog 权威）会话路径解析器。

以 ``SessionCatalogStore``（workspace
``navigation/session-catalog.sqlite``）为数据源，实现会话路径、导航和删除
所需的权威查询接口。

红线（模块边界，违反即失去本轮资格）：

- **唯一权威**：SQLite catalog 是唯一目录数据源；定位只在单次同步操作内复用，
  不跨操作保存节点或替代 catalog 读取。
- **folder 无物理目录**：新模型 folder 是 SQLite-only 节点，使用独立的
  ``SessionCatalogFolderProjection``；``resolve_folder_dir`` 恒
  ``RuntimeError``。
- **逻辑移动不搬磁盘**：导航 operation executor 只改 SQLite
  ``parent_node_id``，不搬任何物理目录、不改写
  ``session.json``、不改 fork/delegation lineage/Session kind 或已封存
  context；执行中 Session 可移动（design.md §9）。
语义基准：design.md §9（统一两级 resolver；逻辑导航移动不搬磁盘；
folder 无物理目录；Gateway 只消费受控 catalog export）。

错误分类约定（沿用 ``session_catalog_store.py``）：``TypeError`` 类型错、
``ValueError`` 形态非法、``KeyError`` 目标不存在、``RuntimeError`` 语义
冲突/外部改动 fail closed。
"""

from __future__ import annotations

import json
import stat
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import (
    AbstractContextManager,
    AsyncExitStack,
    asynccontextmanager,
    closing,
    contextmanager,
    nullcontext,
)
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, TypeAlias

from app.core.exceptions import NotFoundError
from app.core.identifier import validate_thread_id
from app.core.session_catalog_store import (
    SessionCatalogNode,
    SessionCatalogStore,
    SessionCreationRecord,
    SubtreeDeleteRecord,
)
from app.core.session_catalog_store.contracts import CatalogTransactionHook
from app.core.session_catalog_store.queries import CatalogReadRange
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore, ThreadCreationRecord
from app.core.session_control_store.access import SessionControlAccess
from app.core.session_control_store.contracts import ThreadSelection
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    OperationHolderGate,
    SessionDeletionPendingError,
    SessionLifecycleGate,
)
from app.core.session_subtree_delete import (
    SessionSubtreeDeleteService,
    SubtreeDeleteResult,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.session_catalog import SessionKind, SharedForkPrefix, SharedForkSegment

__all__ = [
    "SessionCatalogFolderProjection",
    "SessionCatalogNodeProjection",
    "SessionCatalogPathResolver",
    "SessionCatalogSessionProjection",
    "SessionChildSummary",
]

# store.list_children 直接子节点投影的分页粒度。
_LIST_CHILDREN_PAGE_LIMIT = 512


@dataclass(frozen=True, slots=True)
class SessionChildSummary:
    """直接逻辑子会话摘要（title 即 catalog display_name）。"""

    session_id: str
    title: str
    created_at: str


@dataclass(frozen=True, slots=True)
class SessionCatalogFolderProjection:
    """SQLite-only folder 节点投影。"""

    node_id: str
    kind: Literal["folder"]
    parent_node_id: str | None
    name: str
    node_revision: int
    # catalog 权威 state：active=已提交可见；deleting=逻辑删除中（读路径按语义
    # 将其从目录树暂时隐藏，但保留 state 让前端区分 pending 与 committed）。
    state: Literal["active", "deleting"] = "active"


@dataclass(frozen=True, slots=True)
class SessionCatalogSessionProjection:
    """带稳定物理 locator 的 session 节点投影。"""

    node_id: str
    kind: Literal["session"]
    parent_node_id: str | None
    name: str
    title_source: str
    node_revision: int
    created_at: datetime
    updated_at: datetime
    storage_relative_path: str
    workspace_id: str
    main_thread_id: str
    session_kind: SessionKind
    context_source_session_id: str | None
    archived_at: str | None = None
    parent_session_id: str | None = None
    state: Literal["active", "deleting"] = "active"


SessionCatalogNodeProjection: TypeAlias = (
    SessionCatalogFolderProjection | SessionCatalogSessionProjection
)


class _ThreadResolution(threading.local):
    """同一同步操作可切换写入方的 Context，定位结果不随 Context 复制到其它线程。"""

    nodes: dict[tuple[str, str], Path] | None = None


class _ExecutionControlReader:
    """执行期间只保留一个空闲定位连接，不保留路径查询结果或读事务。"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._lock = threading.Lock()
        self._closed = False
        self._idle: tuple[Path, int, int, SessionControlStore] | None = None

    @contextmanager
    def borrow(self, path: Path) -> Iterator[SessionControlStore]:
        info = path.stat()
        identity = path, info.st_dev, info.st_ino
        with self._lock:
            idle, self._idle = self._idle, None
        if idle is not None and idle[:3] != identity:
            idle[3].close()
            idle = None
        reader = idle[3] if idle else SessionControlStore(path, read_only=True)
        try:
            if idle:
                reader.require_supported_schema()
            yield reader
        except BaseException:
            reader.close()
            raise
        with self._lock:
            if info.st_ino and not self._closed and self._idle is None:
                self._idle = (*identity, reader)
                return
        reader.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, None
        if idle:
            idle[3].close()


class SessionCatalogPathResolver:
    """以 SessionCatalogStore（SQLite catalog）为数据源的会话路径解析器。

    节点与父链全部消费 store 的 SQLite 同一读快照；导航写入由 operation
    executor 持有，解析器只转发共享删除恢复生命周期。
    """

    def __init__(
        self,
        *,
        store: SessionCatalogStore,
        sessions_root: Path,
        workspace_id: str,
        delete_service: SessionSubtreeDeleteService,
    ) -> None:
        if not isinstance(store, SessionCatalogStore):
            raise TypeError(f"store 必须是 SessionCatalogStore: {store!r}")
        if not isinstance(sessions_root, Path):
            raise TypeError(f"sessions_root 必须是 Path: {sessions_root!r}")
        if not isinstance(workspace_id, str) or not workspace_id:
            raise ValueError(f"workspace_id 不能为空: {workspace_id!r}")
        if not isinstance(delete_service, SessionSubtreeDeleteService):
            raise TypeError(
                f"delete_service 必须是 SessionSubtreeDeleteService: "
                f"{delete_service!r}"
            )
        self.sessions_root = sessions_root.expanduser().resolve()
        # resolver 与 catalog store 必须指向同一物理根（locator 解析、
        # staging/隔离区定位一致的前提），不一致 fail fast。
        if self.sessions_root != store.sessions_root:
            raise ValueError(
                "sessions_root 与 catalog store 的 sessions_root 不一致: "
                f"resolver={self.sessions_root}, store={store.sessions_root}"
            )
        self._store = store
        self.control_access = SessionControlAccess(self.resolve_session_control_path)
        self._workspace_id = workspace_id
        self._delete_service = delete_service
        self._topology_gate = NavigationTopologyGate(self.sessions_root)
        self._session_gate = SessionLifecycleGate(self.sessions_root)
        self._consistency_verified = False
        self._thread_resolution = _ThreadResolution()
        self._execution_reader: ContextVar[_ExecutionControlReader | None] = ContextVar(
            "catalog_execution_reader", default=None,
        )

    # ------------------------------------------------------------------
    # 公开装配属性
    # ------------------------------------------------------------------

    @property
    def catalog_store(self) -> SessionCatalogStore:
        """权威 catalog store 只读访问（8.5 装配面；不开放写事务）。"""
        return self._store

    @property
    def workspace_id(self) -> str:
        """返回本 resolver 绑定的 workspace_id（catalog 行归属键）。"""
        return self._workspace_id

    async def delete_subtree(
        self,
        *,
        idempotency_key: str,
        root_node_id: str,
        mark_transaction_hook: CatalogTransactionHook | None = None,
        finish_transaction_hook: CatalogTransactionHook | None = None,
        deadline: float | None = None,
    ) -> SubtreeDeleteResult:
        """以调用方给定 key 进入**共享**子树删除流（确定性恢复锚点）。

        直接转发到已装配、已绑定 drain 回调的共享 ``_delete_service``：同 key
        重入按既有 record 定点继续，不新造第二套删除实现。供 8.1-G 的导航
        mutation worker 以 operation_id 作稳定恢复 key。
        """
        return await self._delete_service.delete(
            idempotency_key=idempotency_key,
            root_node_id=root_node_id,
            mark_transaction_hook=mark_transaction_hook,
            finish_transaction_hook=finish_transaction_hook,
            deadline=deadline,
        )

    def bind_session_drain_callback(
        self,
        callback: Callable[[str], Awaitable[None]],
        *, holders: tuple[OperationHolderGate, ...] = (),
    ) -> None:
        """把单一运行时/资源复合 drain 回调绑定到共享子树删除流。"""
        self._delete_service.set_session_drain_callback(callback, holders=holders)

    def bind_thread_deletion_drain(self, callback: Callable[[str], Awaitable[None]]) -> None:
        self._delete_service.bind_thread_deletion_drain(callback)

    def bind_fork_retention_release_callback(
        self, callback: Callable[[str], Awaitable[None]],
    ) -> None:
        """绑定同一删除流的 gate 外 fork retention 释放阶段。"""
        self._delete_service.set_fork_retention_release_callback(callback)

    def bind_fork_child_abort_callback(self, callback: Callable[[str, ThreadCreationRecord], Awaitable[bool]]) -> None:
        """把未发布 fork child 的定点清理交给原 fork owner。"""
        self._delete_service.set_fork_child_abort_callback(callback)

    # ------------------------------------------------------------------
    # 节点投影
    # ------------------------------------------------------------------

    def _project_node(
        self, node: SessionCatalogNode, parent_session_id: str | None = None
    ) -> SessionCatalogNodeProjection:
        """把 catalog 行投影为明确的 catalog 节点类型。

        ``name`` 只来自 catalog；folder 无物理目录或时间字段，session 的
        物理路径由受检 storage locator 解析。运行时需要路径时必须调用
        ``resolve_session_node``，不能从可空 ``path`` 字段猜测。
        """
        if node.kind == "folder":
            return SessionCatalogFolderProjection(
                node_id=node.node_id,
                kind=node.kind,
                parent_node_id=node.parent_node_id,
                name=node.display_name,
                node_revision=node.revision,
                state=node.state,
            )
        if node.storage_relative_locator is None:
            raise RuntimeError(
                "session 节点缺少 storage_relative_locator"
                f"（catalog 被外部改动，fail closed）: node_id={node.node_id}"
            )
        if node.created_at is None:
            raise RuntimeError(
                "session 节点缺少 created_at"
                f"（catalog 被外部改动，fail closed）: node_id={node.node_id}"
            )
        if node.title_source not in ("default", "user", "auto"):
            raise RuntimeError(
                "session 节点缺少合法 title_source"
                f"（catalog 被外部改动，fail closed）: node_id={node.node_id}, "
                f"title_source={node.title_source!r}"
            )
        self._store.resolve_session_locator(node.storage_relative_locator)
        created_at = datetime.fromisoformat(node.created_at)
        if node.updated_at is None or node.main_thread_id is None:
            raise RuntimeError(f"session 节点缺少权威业务字段: node_id={node.node_id}")
        if node.session_kind not in ("normal", "context_fork"):
            raise RuntimeError(f"session 节点业务 kind 非法: node_id={node.node_id}, kind={node.session_kind!r}")
        return SessionCatalogSessionProjection(
            node_id=node.node_id,
            kind=node.kind,
            parent_node_id=node.parent_node_id,
            name=node.display_name,
            title_source=node.title_source,
            node_revision=node.revision,
            created_at=created_at,
            updated_at=datetime.fromisoformat(node.updated_at),
            storage_relative_path=node.storage_relative_locator[len("sessions/"):],
            workspace_id=node.workspace_id,
            main_thread_id=node.main_thread_id,
            session_kind=node.session_kind,
            context_source_session_id=node.context_source_session_id,
            archived_at=node.archived_at,
            parent_session_id=parent_session_id,
            state=node.state,
        )

    # ------------------------------------------------------------------
    # 全量/子树节点聚合
    # ------------------------------------------------------------------

    def _ensure_consistency_verified(self) -> None:
        """首次读取前做一次全表一致性校验。"""
        if self._consistency_verified:
            return
        self._store.verify_workspace_consistency(workspace_id=self._workspace_id)
        self._consistency_verified = True

    def _list_all_catalog_nodes(
        self,
        *,
        include_deleting: bool = False,
        kind: Literal["session", "folder"] | None = None,
    ) -> list[SessionCatalogNode]:
        """按 node_id 稳定序返回 catalog 根可达节点。

        ``include_deleting=False``（读路径默认）时按 design.md §9 语义把
        ``deleting`` 子树暂时从目录树隐藏：单一节点进入 deleting 不再拖垮
        整棵目录的读取。删除恢复链路如需完整视图显式传 ``True``。
        """
        self._ensure_consistency_verified()
        return self._store.read_reachable_nodes(include_deleting=include_deleting, kind=kind)

    @staticmethod
    def _nearest_session_ancestor_from_map(
        parent_node_id: str | None,
        nodes_by_id: dict[str, SessionCatalogNode],
        ancestors: dict[str, str | None],
    ) -> str | None:
        """按 catalog 父链计算最近 session 祖先。

        传入 session 直接返回自身，folder 沿父链向上查找。
        """
        current_id = parent_node_id
        visited: set[str] = set()
        while current_id is not None and current_id not in ancestors:
            if current_id in visited:
                raise RuntimeError(f"会话目录包含循环: {current_id}")
            visited.add(current_id)
            node = nodes_by_id.get(current_id)
            if node is None:
                raise RuntimeError(f"物理会话节点父节点不存在: {current_id}")
            if node.kind == "session":
                ancestors[current_id] = node.node_id
                break
            current_id = node.parent_node_id
        ancestor = ancestors.get(current_id) if current_id is not None else None
        ancestors.update((node_id, ancestor) for node_id in visited)
        return ancestor

    # ------------------------------------------------------------------
    # 初始化与缓存适配
    # ------------------------------------------------------------------

    def initialize(self) -> None:
        """校验 catalog 全表一致性（fail closed）。

        store 已构造即视为可读；启动装配仍显式调用本方法，确保工作区
        catalog 在业务服务接管前通过完整性校验。
        """
        self._store.verify_workspace_consistency(workspace_id=self._workspace_id)
        _, nodes = self._store.read_nodes_snapshot()
        for node in nodes:
            if node.kind != "session" or node.state != "active":
                continue
            directory = self._store.resolve_session_locator(node.storage_relative_locator)
            manifest = json.loads((directory / "session.json").read_text(encoding="utf-8"))
            expected = {
                "session_id": node.node_id,
                "workspace_id": node.workspace_id,
                "created_at": node.created_at,
            }
            if manifest != expected or node.workspace_id != self._workspace_id:
                raise RuntimeError(
                    "会话与当前工作区后端标识不一致或身份 envelope 损坏: "
                    f"session_id={node.node_id}, manifest={manifest!r}, "
                    f"catalog_identity={expected!r}, backend_workspace_id={self._workspace_id!r}"
                )
        self._consistency_verified = True

    def list_nodes(
        self, *, kind: Literal["session", "folder"] | None = None,
    ) -> list[SessionCatalogNodeProjection]:
        """返回 SQLite catalog 指定类型节点投影（按 node_id 稳定排序）。"""
        return [
            self._project_node(node)
            for node in self._list_all_catalog_nodes(kind=kind)
        ]

    def maintenance_node_range(self, *, after: str, limit: int) -> list[tuple[str, bool]]:
        return self._store.maintenance_node_range(after=after, limit=limit)

    def catalog_snapshot(
        self, *, check: Callable[[], None] | None = None,
    ) -> tuple[int, list[SessionCatalogNodeProjection]]:
        """在同一 catalog 读快照中返回 navigation revision 与节点投影。"""
        if check is not None:
            check()
        self._ensure_consistency_verified()
        navigation_revision, nodes = self._store.read_nodes_snapshot(check=check)
        by_id = {node.node_id: node for node in nodes}
        # 仅在本次快照内复用已走过的父链，避免深层目录逐节点重复追溯。
        ancestors: dict[str, str | None] = {}
        projected: list[SessionCatalogNodeProjection] = []
        for node in nodes:
            if check is not None:
                check()
            projected.append(self._project_node(
                node, self._nearest_session_ancestor_from_map(node.parent_node_id, by_id, ancestors)
            ))
        return navigation_revision, projected

    def project_catalog_range(self, scope: CatalogReadRange) -> list[SessionCatalogNodeProjection]:
        """有界读取沿用同一 catalog 行投影和冻结 locator 校验。"""
        self._ensure_consistency_verified()
        return [self._project_node(node, scope.parent_session_ids[node.node_id]) for node in scope.nodes]

    def session_list_page(
        self, *, skip: int, limit: int, cursor: str | None
    ) -> tuple[list[SessionCatalogSessionProjection], int, str | None, bool]:
        """索引分页与完整 DTO 投影均只消费同一 catalog 读事务。"""
        self._ensure_consistency_verified()
        nodes, parents, total, next_cursor, has_more = self._store.read_session_list_page(
            skip=skip, limit=limit, cursor=cursor
        )
        projected = [self._project_node(node, parents[node.node_id]) for node in nodes]
        sessions: list[SessionCatalogSessionProjection] = []
        for node in projected:
            if not isinstance(node, SessionCatalogSessionProjection):
                raise RuntimeError(f"会话列表返回非 session 节点: {node.node_id}")  # noqa: TRY004 - catalog 行损坏。
            sessions.append(node)
        return sessions, total, next_cursor, has_more

    # ------------------------------------------------------------------
    # 读方法
    # ------------------------------------------------------------------

    def get_node(self, node_id: str) -> SessionCatalogNodeProjection:
        """返回节点投影；不存在抛 KeyError。"""
        self._ensure_consistency_verified()
        node, parent_session_id = self._store.read_node_with_session_parent(node_id)
        return self._project_node(node, parent_session_id)

    @staticmethod
    def require_active_session_node(node: SessionCatalogNodeProjection) -> SessionCatalogSessionProjection:
        if not isinstance(node, SessionCatalogSessionProjection):
            raise NotFoundError(f"Session {node.node_id} not found")
        if node.state != "active":
            raise SessionDeletionPendingError(
                "session_deletion_pending: catalog owner 正在删除，"
                f"拒绝新业务准入: session_id={node.node_id!r}, state={node.state!r}"
            )
        return node

    def require_active_session(self, session_id: str) -> SessionCatalogSessionProjection:
        try:
            node = self.get_node(session_id)
        except KeyError as error:
            raise NotFoundError(f"Session {session_id} not found") from error
        return self.require_active_session_node(node)

    @asynccontextmanager
    async def directory_write_admission(self, session_id: str) -> AsyncIterator[None]:
        """归档与删除共用原分层锁，调用方按操作决定是否要求 Session active。"""
        async with (
            AsyncExitStack() as admission,
            self._session_gate.admit(
                self._topology_gate, admission, session_id, exclusive=True, topology_exclusive=True,
            ),
        ):
            yield

    def resolve_session_control_path(self, session_id: str) -> Path:
        """定位已发布控制库；父删除移走控制库后可按父回执接续。"""
        self._ensure_consistency_verified()
        node = self._store.get_node(session_id)
        if node.kind != "session":
            raise NotFoundError(f"Session {session_id} not found")
        path = self._session_directory(node, allow_missing=node.state != "active") / CONTROL_DATABASE_NAME
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError as error:
            if node.state != "active":
                raise NotFoundError(f"Session {session_id} 的控制库已由父删除移走") from error
            raise RuntimeError(f"Session control 数据库缺失: session_id={session_id}") from error
        if not stat.S_ISREG(mode):
            raise RuntimeError(f"Session control 数据库不是普通文件: session_id={session_id}")
        return path

    def resolve_session_node(self, session_id: str) -> Path:
        """按稳定会话 ID 返回日期桶中的绝对会话目录（含存在性校验）。"""
        self._ensure_consistency_verified()
        return self._session_directory(self._store.get_node(session_id))

    def _session_directory(self, node: SessionCatalogNode, *, allow_missing: bool = False) -> Path:
        session_id = node.node_id
        if node.kind != "session":
            raise RuntimeError(f"节点不是会话: node_id={session_id}")
        if node.storage_relative_locator is None:
            raise RuntimeError(
                "session 节点缺少 storage_relative_locator"
                f"（catalog 被外部改动，fail closed）: node_id={session_id}"
            )
        path = self._store.resolve_session_locator(node.storage_relative_locator)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            if allow_missing:
                return path
            mode = 0
        if not stat.S_ISDIR(mode):
            raise RuntimeError(
                "会话物理目录缺失或不是普通目录，拒绝解析（fail closed）: "
                f"session_id={session_id}"
            )
        return path

    def resolve_prepared_session_node(
        self,
        record: SessionCreationRecord,
    ) -> Path:
        """按同一 durable preparing record 解析尚未发布的精确 Session 目录。"""
        if not isinstance(record, SessionCreationRecord):
            raise TypeError(
                f"record 必须是 SessionCreationRecord: {record!r}"
            )
        self._ensure_consistency_verified()
        stored = self._store.get_creation_record(
            record.session_creation_idempotency_key
        )
        if stored != record:
            raise RuntimeError(
                "prepared SessionCreationRecord 与 durable row 不一致，拒绝解析: "
                f"key={record.session_creation_idempotency_key!r}"
            )
        if record.workspace_id != self._workspace_id:
            raise RuntimeError(
                "prepared record workspace 不属于当前 resolver: "
                f"record={record.workspace_id!r}, resolver={self._workspace_id!r}"
            )
        if record.state != "preparing":
            raise RuntimeError(
                "prepared Session 解析要求 state=preparing: "
                f"session_id={record.session_id}, state={record.state}"
            )
        if record.purpose not in ("normal", "context_fork", "workspace_copy"):
            raise RuntimeError(
                "prepared record purpose 非法（fail closed）: "
                f"purpose={record.purpose!r}"
            )
        staging = self.sessions_root / ".staging" / record.session_id
        target = self._store.resolve_session_locator(
            record.storage_relative_locator
        )
        staging_exists = staging.exists() or staging.is_symlink()
        target_exists = target.exists() or target.is_symlink()
        if staging_exists == target_exists:
            raise RuntimeError(
                "prepared record 必须且只能定位到 staging 或 frozen locator: "
                f"session_id={record.session_id}, staging_exists={staging_exists}, "
                f"target_exists={target_exists}"
            )
        path = staging if staging_exists else target
        if not path.is_dir() or path.is_symlink():
            raise RuntimeError(
                "prepared Session 物理目录缺失或不是普通目录: "
                f"session_id={record.session_id}"
            )
        return path

    def resolve_prepared_thread_node(
        self,
        record: SessionCreationRecord,
        thread_id: str,
    ) -> Path:
        """导入可按私有控制库已发布的 child locator 解析；不开放公共读入口。"""
        path = self.resolve_prepared_session_node(record)
        validate_thread_id(thread_id)
        if thread_id == record.main_thread_id:
            thread_path = path / "threads" / thread_id
        elif record.purpose == "workspace_copy":
            with closing(SessionControlStore(path / CONTROL_DATABASE_NAME, read_only=True)) as control:
                thread_path = path / control.get_published_child_thread_locator(thread_id)
        else:
            raise KeyError(f"prepared Session 尚无目标 child thread: {record.session_id}, {thread_id}")
        if (path / "threads").is_symlink() or thread_path.is_symlink() or not thread_path.is_dir():
            raise RuntimeError(
                "prepared main thread 物理目录缺失或不是普通目录: "
                f"session_id={record.session_id}, thread_id={thread_id}"
            )
        return thread_path

    @asynccontextmanager
    async def execution_reader(self, session_id: str) -> AsyncIterator[None]:
        reader = _ExecutionControlReader(session_id)
        token = self._execution_reader.set(reader)
        try:
            yield
        finally:
            self._execution_reader.reset(token)
            await run_sync_shielded(reader.close)

    @contextmanager
    def thread_resolution_scope(self) -> Iterator[None]:
        """同次同步操作共用已验证 locator；不得跨 await，退出后下次重新校验。"""
        if self._thread_resolution.nodes is not None:
            yield
            return
        self._thread_resolution.nodes = {}
        try:
            yield
        finally:
            self._thread_resolution.nodes = None

    def resolve_thread_node(
        self, session_id: str, thread_id: str, *, control: SessionControlStore | None = None,
    ) -> Path:
        """按受检 SessionThread 解析线程资源目录。"""
        if control is not None:
            validate_thread_id(thread_id)
            with self._open_published_threads(session_id, [thread_id], control=control) as (_, paths):
                return paths[thread_id]
        return self.resolve_thread_nodes(session_id, [thread_id])[thread_id]

    def resolve_readable_thread_node(self, session_id: str, thread_id: str) -> Path:
        validate_thread_id(thread_id)
        with self._open_published_threads(session_id, [thread_id], require_present=True) as (_, paths):
            # 仅向同次普通定位提供已核验路径。可读性检查本身仍每次执行。
            if (nodes := self._thread_resolution.nodes) is not None:
                nodes[session_id, thread_id] = paths[thread_id]
            return paths[thread_id]

    def thread_selection(self, session_id: str, thread_id: str) -> ThreadSelection:
        validate_thread_id(thread_id)
        with self._open_published_threads(session_id, [thread_id]) as (control, _):
            return control.get_thread_selection(thread_id)

    def shared_fork_prefix(self, session_id: str, thread_id: str) -> SharedForkPrefix | None:
        validate_thread_id(thread_id)
        if self.main_thread_id(session_id) == thread_id:
            return None
        with self._open_published_threads(session_id, [thread_id]) as (control, _):
            completion = control.get_published_child_fork_completion(thread_id)
            if completion is None:
                return None
            if (completion.target_session_id, completion.target_thread_id) != (session_id, thread_id):
                raise RuntimeError("Fork 完成证明与当前 SessionThread 不一致")
            return completion.shared_prefix

    def _control_reader(self, session_id: str, path: Path) -> AbstractContextManager[SessionControlStore]:
        execution = self._execution_reader.get()
        if execution is not None and execution.session_id == session_id:
            return execution.borrow(path)
        return closing(SessionControlStore(path, read_only=True))

    def read_session_control(self, session_id: str) -> AbstractContextManager[SessionControlStore]:
        """每次重新定位控制库，执行期间只复用空闲的只读连接。"""
        return self._control_reader(session_id, self.resolve_session_control_path(session_id))

    def require_thread_archive_open(self, session_id: str, thread_id: str) -> None:
        """每次准入重新读取归档和删除状态，执行期只复用空闲连接。"""
        with self.read_session_control(session_id) as control:
            control.require_thread_archive_open(session_id, thread_id)

    def retained_shared_fork_segments(self, session_id: str, thread_id: str) -> tuple[SharedForkSegment, ...]:
        """Rollout 在持有原写入锁时读取冻结和已发布引用的保留范围。"""
        with self.read_session_control(session_id) as control:
            return control.retained_shared_fork_segments(thread_id)

    def resolve_thread_nodes(self, session_id: str, thread_ids: Sequence[str]) -> dict[str, Path]:
        """同批定位只打开一次父控制库；逐线程仍校验发布事实、冻结 locator 和目录。"""
        nodes = self._thread_resolution.nodes
        resolved: dict[str, Path] = {}
        for thread_id in thread_ids:
            validate_thread_id(thread_id)
            key = (session_id, thread_id)
            if nodes is not None and key in nodes:
                resolved[thread_id] = nodes[key]
        pending = [thread_id for thread_id in thread_ids if thread_id not in resolved]
        if not pending:
            return resolved
        with self._open_published_threads(session_id, pending) as (_, paths):
            resolved.update(paths)
            if nodes is not None:
                nodes.update(((session_id, thread_id), path) for thread_id, path in paths.items())
        return resolved

    def resolve_thread_cleanup_path(self, session_id: str, thread_id: str) -> Path:
        """原资源已结清后定位已删除 Thread，允许上次收尾已移走目录。"""
        validate_thread_id(thread_id)
        with self._open_published_threads(session_id, [thread_id], for_cleanup=True) as (_, paths):
            return paths[thread_id]

    @contextmanager
    def _open_published_threads(
        self, session_id: str, thread_ids: list[str], *, require_present: bool = False,
        control: SessionControlStore | None = None, for_cleanup: bool = False,
    ) -> Iterator[tuple[SessionControlStore, dict[str, Path]]]:
        self._ensure_consistency_verified()
        node = self._store.get_node(session_id)
        session_dir = self._session_directory(node)
        control_path = session_dir / CONTROL_DATABASE_NAME
        if not control_path.is_file() or control_path.is_symlink():
            raise RuntimeError(
                "Session control 数据库缺失或不是普通文件，拒绝解析 "
                f"thread（fail closed）: session_id={session_id}, "
                f"thread_id={thread_ids[0]}"
            )
        if control is not None and control.database_path != control_path:
            raise RuntimeError(f"Thread 定位收到其它 Session 的控制连接: session_id={session_id}")
        access = nullcontext(control) if control is not None else self._control_reader(session_id, control_path)
        with access as reader:
            paths = {}
            for thread_id in thread_ids:
                if require_present:
                    reader.require_thread_present(session_id, thread_id)
                if thread_id == node.main_thread_id and not for_cleanup:
                    reader.verify_matches_catalog_main_thread(thread_id)
                    locator = f"threads/{thread_id}"
                else:
                    locator = reader.get_published_child_thread_locator(thread_id)
                thread_path = session_dir / locator
                try:
                    mode = thread_path.lstat().st_mode
                except FileNotFoundError:
                    mode = None
                if (session_dir / "threads").is_symlink() or not (
                    for_cleanup if mode is None else stat.S_ISDIR(mode)
                ):
                    raise RuntimeError(
                        "已发布 thread 的冻结 locator 缺失或不是普通目录，"
                        f"拒绝解析（fail closed）: session_id={session_id}, "
                        f"thread_id={thread_id}"
                    )
                paths[thread_id] = thread_path
            yield reader, paths

    def resolve_session_node_for_runtime(self, session_id: str) -> Path:
        """运行时解析会话目录，统一走 SQLite catalog 路径校验。"""
        return self.resolve_session_node(session_id)

    def main_thread_id(self, session_id: str) -> str:
        """返回 Session 的唯一权威 main thread id（catalog 冻结指针）。

        ``(session_id, thread_id)`` 定位中的 thread 半必须来自 catalog，不能由
        调用方用 session id 冒充；节点不是 session、缺 main_thread_id 或
        catalog 被外部改动时 fail closed。
        """
        self._ensure_consistency_verified()
        node = self._store.get_node(session_id)
        if node.kind != "session" or node.main_thread_id is None:
            raise RuntimeError(
                "main thread 解析要求 session 节点且 catalog 已冻结 "
                f"main_thread_id（fail closed）: session_id={session_id!r}, "
                f"kind={node.kind!r}, main_thread_id={node.main_thread_id!r}"
            )
        return node.main_thread_id

    def resolve_folder_dir(self, folder_id: str) -> Path:
        """恒 RuntimeError：新模型 folder 无物理目录（design.md §9）。

        节点不存在抛 KeyError；存在的 folder 一律拒绝物理路径解析。
        """
        self._store.get_node(folder_id)
        raise RuntimeError(
            "folder 无物理目录（新模型 folder 是 SQLite-only 节点，"
            f"design.md §9）: folder_id={folder_id}"
        )

    def relative_path(self, node_id: str) -> str:
        """返回 session 的 storage locator 相对 sessions_root 的 POSIX 路径。

        仅 session 节点具有 storage locator；folder 无物理路径。
        """
        node = self._store.get_node(node_id)
        if node.kind != "session" or node.storage_relative_locator is None:
            raise RuntimeError(
                "folder 无物理目录，relative_path 仅支持 session 节点"
                f"（新模型语义）: node_id={node_id}, kind={node.kind}"
            )
        return node.storage_relative_locator[len("sessions/"):]

    def workspace_relative_path(self, node_id: str) -> str:
        """返回 session 目录相对 workspace 根的 POSIX 路径。

        workspace 根按标准布局 ``<workspace>/.bkyd/sessions`` 从
        sessions_root 上溯两级取得；布局不符 fail closed。
        """
        relative = self.relative_path(node_id)
        workspace_root = self.sessions_root.parent.parent
        try:
            prefix = self.sessions_root.relative_to(workspace_root).as_posix()
        except ValueError as error:
            raise RuntimeError(
                "sessions_root 不在标准 .bkyd 布局下，无法计算 workspace "
                f"相对路径: sessions_root={self.sessions_root}"
            ) from error
        return f"{prefix}/{relative}"

    def child_nodes(self, node_id: str) -> list[SessionCatalogNodeProjection]:
        """返回直接子节点投影（store.list_children 全量分页，稳定序）。

        节点不存在抛 KeyError；目录结构异常直接 fail closed。``deleting``
        子节点按 §9 语义暂时隐藏（与 :meth:`list_nodes` 一致）。
        """
        self._ensure_consistency_verified()
        items: list[SessionCatalogNodeProjection] = []
        cursor: str | None = None
        while True:
            page, next_cursor, has_more = self._store.list_children(
                node_id,
                limit=_LIST_CHILDREN_PAGE_LIMIT,
                cursor=cursor,
            )
            items.extend(
                self._project_node(node)
                for node in page
                if node.state == "active"
            )
            if not has_more:
                break
            cursor = next_cursor
        return items

    def child_session_summary(
        self,
        session_id: str,
        *,
        limit: int,
    ) -> tuple[int, list[SessionChildSummary], bool]:
        """返回直接逻辑子会话摘要。

        「直接逻辑子会话」按最近 session 祖先归属：目标 session 的全部
        session 节点（含经 folder 间接挂载者）。items 元素为
        :class:`SessionChildSummary`（id/title/created_at，title 即
        catalog display_name）。
        """
        if limit < 1:
            raise ValueError("子会话摘要 limit 必须大于 0")
        node = self._store.get_node(session_id)
        if node.kind != "session":
            raise KeyError(f"物理会话节点不存在: {session_id}")
        all_nodes = self._list_all_catalog_nodes(include_deleting=True)
        nodes_by_id = {item.node_id: item for item in all_nodes}
        ancestors: dict[str, str | None] = {}
        summaries: list[SessionChildSummary] = []
        for candidate in all_nodes:
            if candidate.kind != "session":
                continue
            # deleting 是已逻辑删除的 pending 状态，不能作为「可见子会话」计数。
            if candidate.state != "active" or candidate.archived_at is not None:
                continue
            if (
                self._nearest_session_ancestor_from_map(
                    candidate.parent_node_id,
                    nodes_by_id,
                    ancestors,
                )
                != session_id
            ):
                continue
            summaries.append(
                SessionChildSummary(
                    session_id=candidate.node_id,
                    title=candidate.display_name,
                    created_at=candidate.created_at or "",
                )
            )
        return len(summaries), summaries[:limit], len(summaries) > limit

    def descendant_session_ids(
        self,
        node_id: str,
        *,
        include_self: bool = False,
    ) -> list[str]:
        """递归 CTE 返回全部后代 session ID（按 node_id 排序）。"""
        node = self._store.get_node(node_id)
        ids = self._store.descendant_session_ids(node_id)
        if include_self and node.kind == "session":
            ids = sorted([*ids, node_id])
        return ids

    def nearest_session_ancestor(self, node_id: str | None) -> str | None:
        """返回最近 session 祖先 ID（包含传入节点本身）。

        传入节点是 session 时直接返回它；否则沿父链向上找第一个
        session。节点缺失转换为 RuntimeError，并保留节点 ID 诊断信息。
        """
        if node_id is None:
            return None
        self._ensure_consistency_verified()
        try:
            node = self._store.get_node(node_id)
        except KeyError as error:
            raise RuntimeError(f"物理会话节点不存在: {node_id}") from error
        if node.kind == "session":
            return node.node_id
        return self._store.nearest_session_ancestor(node_id)

    def breadcrumb(self, node_id: str) -> list[SessionCatalogNodeProjection]:
        """返回从根到该节点（含自身）的节点投影链。

        每个投影带 catalog ``state``（active/deleting），调用方据此区分
        confirmed 与 pending；本方法不做隐藏过滤，保持面包屑对目标节点的
        可解析性，物理目录缺失（deleting 已隔离）不再 fail closed。
        """
        self._ensure_consistency_verified()
        return [
            self._project_node(node) for node in self._store.breadcrumb(node_id)
        ]

    # ------------------------------------------------------------------
    # Catalog 变更版本
    # ------------------------------------------------------------------

    @property
    def revision(self) -> int:
        """由真实 nodes 行变化推进的单调导航 revision，用于目录缓存失效。"""
        return self._store.current_navigation_revision()

    # ------------------------------------------------------------------
    def resolve_operation_replay_node(self, session_id: str, *, now: datetime) -> Path:
        """仅供独立 operation owner 核原请求后只读恢复，不开放普通 resolver。"""
        return self._delete_service.resolve_operation_replay_node(session_id, now=now)

    async def collect_expired_operation_replays(self, *, now: datetime) -> datetime | None:
        return await self._delete_service.collect_expired_operation_replays(now=now)

    def pending_subtree_deletes(self) -> list[SubtreeDeleteRecord]:
        """列出本 workspace 待恢复的子树删除 record（启动恢复的权威依据）。"""
        return self._store.list_pending_subtree_delete_records(self._workspace_id)

    async def recover_pending_subtree_deletes(
        self,
        *,
        mark_transaction_hook: CatalogTransactionHook | None = None,
        finish_transaction_hook: CatalogTransactionHook | None = None,
    ) -> list[SubtreeDeleteResult]:
        """按 SQLite 权威 record 幂等恢复所有未终结的子树删除（崩溃恢复入口）。

        对每条 ``preparing``/``deleting``/``draining`` record 以**原 idempotency
        key** 重入共享删除流：drain 未完成则定点续跑，已 drain 未 finish 则补
        tombstone，全部已完成则幂等返回。不扫描磁盘、不吸收外部改动、不假回滚
        active；任一恢复失败即向上抛错并保留 record，由启动期日志如实暴露。
        """
        results: list[SubtreeDeleteResult] = []
        for record in self.pending_subtree_deletes():
            results.append(
                await self._delete_service.delete(
                    idempotency_key=record.subtree_delete_idempotency_key,
                    root_node_id=record.root_node_id,
                    mark_transaction_hook=mark_transaction_hook,
                    finish_transaction_hook=finish_transaction_hook,
                )
            )
        return results
