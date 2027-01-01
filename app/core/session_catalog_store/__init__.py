"""session-catalog.sqlite 基础设施 facade（单点实现，按垂直链路拆包）。

原先的单文件 ``session_catalog_store.py`` 已按垂直链路拆入本包：形态验证器
与生命周期栅栏（``validators.py``）、DTO/错误/记录解析 helper
（``contracts.py``）、nodes 表读写（``nodes.py``）、fork retention claim
（``fork_retention.py``）、creation record journal（``creation_journal.py``）、
fork source capture（``fork_source_capture.py``）、
subtree delete journal 与空 folder 删除（``subtree_delete.py``）、只读查询
（``queries.py``）、备份与目录一致性（``backup.py``），共享 DDL 与列清单收敛在
``_schema.py``。

本 facade 只保留 ``SessionCatalogStore`` 的类声明（七个本包 mixin）与连接
生命周期方法（``__init__``/``connection``/``close``/``_ensure_open``/
``_connect``/``_initialize``/
``write_transaction``/``_bump_generation``/
``current_generation``/``current_navigation_revision``/``read_transaction``），
并按原名再导出模块级公开符号，
对外契约与导入路径保持不变：``app.core.session_catalog_store.SessionCatalogStore``。

错误分类约定：``TypeError`` 输入类型错误、``ValueError`` 输入形态非法、
``KeyError`` 目标行不存在、``RuntimeError`` 语义冲突。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated

from app.core.failures import failure_detail
from app.core.filesystem import native_io_path
from app.core.session_catalog_store._schema import (
    _CATALOG_METADATA_SEED,
    _CATALOG_METADATA_TABLE_DDL,
    _CREATION_RECORDS_TABLE_DDL,
    _FORK_RETENTION_CLAIMS_TABLE_DDL,
    _FORK_SOURCE_CAPTURES_TABLE_DDL,
    _IDX_CREATION_RECORDS_STATE_DDL,
    _IDX_FORK_RETENTION_SOURCE_DDL,
    _IDX_NAVIGATION_ARCHIVE_TARGET_DDL,
    _IDX_NODES_ARCHIVED_DDL,
    _IDX_NODES_PARENT_DDL,
    _IDX_NODES_SESSION_LIST_DDL,
    _IDX_NODES_WORKSPACE_DDL,
    _IDX_SUBTREE_DELETE_STATE_DDL,
    _NAVIGATION_QUEUE_DDLS,
    _NAVIGATION_REVISION_TRIGGER_DDLS,
    _NODES_ARCHIVE_COLUMN_DDL,
    _NODES_TABLE_DDL,
    _SIBLING_ORDER_DDL,
    _SUBTREE_DELETE_RECORDS_TABLE_DDL,
    _WORKSPACE_COPY_DDLS,
)
from app.core.session_catalog_store.backup import CatalogBackupMixin
from app.core.session_catalog_store.contracts import (
    CatalogBackupManifest,
    CatalogIntegrityReport,
    CatalogMaintenanceRequiredError,
    CatalogNodeChange,
    ForkRetentionClaim,
    SessionCatalogNode,
    SessionCreationPurpose,
    SessionCreationRecord,
    SourceRetainedByForkError,
    SourceRetentionOperationPendingError,
    SubtreeDeleteMarkRejectedError,
    SubtreeDeleteRecord,
    SubtreeFrozenNode,
)
from app.core.session_catalog_store.creation_journal import CreationJournalMixin
from app.core.session_catalog_store.diagnostics import catalog_failure
from app.core.session_catalog_store.fork_retention import ForkRetentionMixin
from app.core.session_catalog_store.fork_source_capture import ForkSourceCaptureMixin
from app.core.session_catalog_store.nodes import CatalogNodesMixin
from app.core.session_catalog_store.queries import (
    CatalogQueriesMixin,
    _register_session_list_functions,
)
from app.core.session_catalog_store.schema_validation import require_catalog_schema
from app.core.session_catalog_store.sqlite_integrity import (
    verify_catalog_sqlite_integrity,
)
from app.core.session_catalog_store.subtree_delete import SubtreeDeleteMixin
from app.core.session_catalog_store.validators import (
    SessionLifecycleFence,
    uuid7_embedded_utc_date,
    validate_path_budget,
    validate_storage_relative_locator,
)
from app.core.session_catalog_store.workspace_copy import WorkspaceCopyMixin
from app.core.sqlite_state import (
    SQLITE_BUSY_TIMEOUT_MS,
    _execute_migration_sql,
    sqlite_file_uri,
    sqlite_transaction,
    validate_resolved_sqlite_path_budget,
)

__all__ = [
    "CatalogBackupManifest",
    "CatalogIntegrityReport",
    "CatalogMaintenanceRequiredError",
    "ForkRetentionClaim",
    "SessionCatalogNode",
    "SessionCatalogStore",
    "SessionCreationPurpose",
    "SessionCreationRecord",
    "SessionLifecycleFence",
    "SourceRetainedByForkError",
    "SourceRetentionOperationPendingError",
    "SubtreeDeleteMarkRejectedError",
    "SubtreeDeleteRecord",
    "SubtreeFrozenNode",
    "catalog_database_path",
    "preview_schema_version",
    "uuid7_embedded_utc_date",
    "validate_path_budget",
    "validate_storage_relative_locator",
]


def catalog_database_path(sessions_root: Path) -> Path:
    """catalog 数据库的唯一位置规则；只计算路径，不创建目录。"""
    root = sessions_root.expanduser().resolve()
    navigation_root = (
        root.parent / "navigation"
        if root.name == "sessions"
        else root.parent / f".{root.name}-session-navigation"
    )
    return navigation_root / "session-catalog.sqlite"


def preview_schema_version(database_path: Path) -> int | None:
    """只读预检：库缺失返回 None；只读账本，不创建、不迁移、不建表。"""
    path = database_path.expanduser()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as connection:
        connection.execute("BEGIN")
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


class SessionCatalogStore(
    CatalogNodesMixin,
    ForkRetentionMixin,
    CreationJournalMixin,
    ForkSourceCaptureMixin,
    SubtreeDeleteMixin,
    CatalogQueriesMixin,
    CatalogBackupMixin,
    WorkspaceCopyMixin,
):
    """session-catalog.sqlite 的 nodes 表与 creation record journal 基础设施。

    SQLite ``nodes`` 表是唯一目录权威。构造时创建 database_path 的父目录，
    但**不创建** sessions_root 目录（store 只管 catalog，不管物理树）。
    创建和删除 journal 与 nodes 同库，由事务保证目录可见性和恢复进度的一致性。
    """

    SCHEMA_VERSION: Annotated[
        int,
        "backyard.version:session.catalog.sqlite",
        "backyard.contract-files:_schema.py",
        "backyard.contract-files:migrations/*.sql",
    ] = 18

    def __init__(self, database_path: Path, sessions_root: Path, *, read_only: bool = False) -> None:
        self.database_path = database_path.expanduser().resolve()
        self.sessions_root = sessions_root.expanduser().resolve()
        validate_resolved_sqlite_path_budget(self.database_path)
        self._read_only = read_only
        if not read_only:
            native_io_path(self.database_path.parent).mkdir(parents=True, exist_ok=True)
        self._closed = False
        self._rollback_failure: BaseException | None = None
        # R18-3：单连接跨线程串行锁（可重入）。本 store 只持有一条共享
        # sqlite3 连接（check_same_thread=False），历史实现无任何锁——跨
        # 线程并发进入 read_transaction/write_transaction 会在同一连接
        # 上交叠出 sqlite3.OperationalError（读侧 BEGIN：
        # cannot start a transaction within a transaction；交叠窗口内的
        # COMMIT 侧变体：cannot commit - no transaction is active，见
        # R17 审查 §E6 与实测复现）。所有连接访问统一在锁内串行；RLock
        # 可重入（同线程事务体内再走本类方法/锁内取 connection 属性），
        # 单线程行为与此前逐行等价。SQLite 操作短，串行化代价可忽略。
        self._commit_listeners: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._last_node_change: CatalogNodeChange | None = None
        self._last_node: tuple[int, int, SessionCatalogNode] | None = None
        self._connection_lock = threading.RLock()
        self._connection = self._connect()
        try:
            with self._connection_lock:
                self._initialize()
        except BaseException:
            self._connection.close()
            self._closed = True
            raise

    @property
    def connection(self) -> sqlite3.Connection:
        """底层连接，仅供诊断与测试直接注入使用；生产写入必须走本类方法。

        R18-3：属性读取（含关闭状态校验）在连接串行锁内完成（锁内暴露）。
        调用方取得连接后的直接 SQL 使用须保持单线程或自行外部同步——绕过
        本类方法的跨线程裸用不在串行化保护范围内（与既有使用约定一致）。
        """
        with self._connection_lock:
            self._ensure_open()
            return self._connection

    def close(self) -> None:
        """关闭底层连接；重复 close 是幂等 no-op。

        R18-3：close 与进行中的事务在锁上串行——他线程事务未结束时
        close 阻塞至其提交/回滚后再关闭（同线程行为不变）。
        """
        with self._connection_lock:
            if self._closed:
                return
            self._connection.close()
            self._closed = True

    def _ensure_open(self) -> None:
        if self._rollback_failure is not None:
            raise RuntimeError(
                failure_detail(
                    self._rollback_failure, stage="catalog-rollback",
                    label="session catalog store 回滚失败，已关闭业务访问: artifact=session_catalog",
                )
            ) from self._rollback_failure
        if self._closed:
            error = RuntimeError(f"session catalog store 已关闭: {self.database_path}")
            raise RuntimeError(failure_detail(
                error, stage="catalog-access",
                label="session catalog store 已关闭: artifact=session_catalog",
            )) from error

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            sqlite_file_uri(self.database_path) + ("?mode=ro" if self._read_only else ""), uri=True,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        _register_session_list_functions(connection)
        try:
            # 已存在的库若页结构损坏（被截断/覆写），``PRAGMA`` 本身即抛
            # ``sqlite3.DatabaseError``；统一转成维护模式错误，绝不允许以
            # 半损坏的权威表继续读写（8.1-F「绝不默默失败」）。
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA schema_version").fetchone()
        except sqlite3.DatabaseError as error:
            connection.close()
            raise CatalogMaintenanceRequiredError(catalog_failure(
                error, database_path=self.database_path, stage="catalog-open",
                reason="session catalog 无法打开（文件损坏或被外部改写，须从备份恢复或进入维护模式核对）",
            )) from error
        return connection

    def _initialize(self) -> None:
        """只初始化全新当前 catalog；其它版本必须经显式维护处理。"""
        current = int(
            self._connection.execute("PRAGMA user_version").fetchone()[0]
        )
        if current != self.SCHEMA_VERSION and (current != 0 or self._read_only):
            if current < self.SCHEMA_VERSION:
                error = CatalogMaintenanceRequiredError(
                    "session catalog schema 旧版不受支持，拒绝自动迁移；"
                    "须通过显式维护流程核对或恢复备份: "
                    f"path={self.database_path}, user_version={current}, "
                    f"required={self.SCHEMA_VERSION}"
                )
                raise CatalogMaintenanceRequiredError(catalog_failure(
                    error, database_path=self.database_path, stage="catalog-version",
                    reason="session catalog schema 旧版不受支持，拒绝自动迁移；须通过显式维护流程核对或恢复备份: "
                    f"user_version={current}, required={self.SCHEMA_VERSION}",
                )) from error
            error = RuntimeError(
                "session catalog schema 版本未知，fail-closed 拒绝打开: "
                f"path={self.database_path}, user_version={current}, "
                f"supported={self.SCHEMA_VERSION}"
            )
            raise RuntimeError(catalog_failure(
                error, database_path=self.database_path, stage="catalog-version",
                reason="session catalog schema 版本未知，fail-closed 拒绝打开: "
                f"user_version={current}, supported={self.SCHEMA_VERSION}",
            )) from error
        if current == 0:
            existing_tables = self._connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if existing_tables:
                error = CatalogMaintenanceRequiredError(
                    "session catalog user_version 为 0 但已包含数据表，"
                    "拒绝按全新库初始化: "
                    f"path={self.database_path}, "
                    f"tables={[str(row[0]) for row in existing_tables]}"
                )
                raise CatalogMaintenanceRequiredError(catalog_failure(
                    error, database_path=self.database_path, stage="catalog-version",
                    reason="session catalog user_version 为 0 但已包含数据表，拒绝按全新库初始化",
                )) from error
        else:
            with self.read_transaction() as connection:
                verify_catalog_sqlite_integrity(
                    connection, database_path=self.database_path, database_label="session catalog",
                )
                require_catalog_schema(
                    connection, database_path=self.database_path, current=current,
                    database_label="session catalog",
                )
        if self._read_only:
            return
        try:
            journal_mode = str(self._connection.execute("PRAGMA journal_mode = WAL").fetchone()[0])
            if journal_mode.lower() != "wal":
                raise RuntimeError(f"SQLite 拒绝 WAL: journal_mode={journal_mode}")
        except (RuntimeError, sqlite3.DatabaseError) as error:
            raise RuntimeError(catalog_failure(
                error, database_path=self.database_path, stage="catalog-journal",
                reason="session catalog 无法启用 WAL",
            )) from error
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            self._connection.execute(_NODES_TABLE_DDL)
            if current == 0:
                self._connection.execute(_NODES_ARCHIVE_COLUMN_DDL)
            self._connection.execute(_IDX_NODES_ARCHIVED_DDL)
            self._connection.execute(_IDX_NODES_PARENT_DDL)
            self._connection.execute(_IDX_NODES_WORKSPACE_DDL)
            self._connection.execute(_IDX_NODES_SESSION_LIST_DDL)
            self._connection.execute(_CREATION_RECORDS_TABLE_DDL)
            self._connection.execute(_FORK_SOURCE_CAPTURES_TABLE_DDL)
            self._connection.execute(_IDX_CREATION_RECORDS_STATE_DDL)
            self._connection.execute(_SUBTREE_DELETE_RECORDS_TABLE_DDL)
            self._connection.execute(_IDX_SUBTREE_DELETE_STATE_DDL)
            self._connection.execute(_FORK_RETENTION_CLAIMS_TABLE_DDL)
            self._connection.execute(_IDX_FORK_RETENTION_SOURCE_DDL)
            self._connection.execute(_CATALOG_METADATA_TABLE_DDL)
            if current == 0:
                self._connection.execute(_CATALOG_METADATA_SEED)
                _execute_migration_sql(self._connection, _SIBLING_ORDER_DDL)
            for trigger_ddl in _NAVIGATION_REVISION_TRIGGER_DDLS:
                self._connection.execute(trigger_ddl)
            for queue_ddl in _NAVIGATION_QUEUE_DDLS:
                self._connection.execute(queue_ddl)
            if current == 0:
                for copy_ddl in _WORKSPACE_COPY_DDLS:
                    self._connection.execute(copy_ddl)
            self._connection.execute(_IDX_NAVIGATION_ARCHIVE_TARGET_DDL)
            if current != self.SCHEMA_VERSION:
                self._connection.execute(
                    f"PRAGMA user_version = {self.SCHEMA_VERSION}"
                )
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")

    @contextmanager
    def write_transaction(
        self, *, committed_change: Callable[[], CatalogNodeChange | None] | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """单个写事务：BEGIN IMMEDIATE 内先验证后写入，异常回滚。

        事务全程持有连接串行锁。组合写入复用调用方已持有的连接。

        提交前无条件自增 ``catalog_metadata.generation``（8.1-F）：每个已提交的
        catalog 写事务恰好推进一次 generation，作为备份/一致性快照的版本锚点。

        公开入口：调用方可在自己持有的连接上执行 node 写方法与同库旁挂
        journal/事件写入，由本事务一次性提交或回滚。
        """
        with self._connection_lock:
            self._ensure_open()
            with sqlite_transaction(
                self._connection, begin=lambda: self._connection.execute("BEGIN IMMEDIATE"),
                isolate_connection=self._isolate_failed_connection,
            ) as connection:
                yield connection
                self._bump_generation(connection)

            # 只在 COMMIT 成功后通知；回滚与读取不产生通知，慢消费者合并为一次失效。
            try:
                if committed_change is not None and (change := committed_change()) is not None:
                    self._last_node_change = change
                for loop, changed in self._commit_listeners:
                    loop.call_soon_threadsafe(changed.set)
            except BaseException as error:
                error.add_note("Session catalog 已提交，提交后观察通知失败")
                raise

    async def changes(self) -> AsyncIterator[None]:
        """订阅当前 catalog owner 的提交；先登记再首读，不丢订阅建立期间的写入。"""
        loop, changed = asyncio.get_running_loop(), asyncio.Event()
        listener = (loop, changed)
        with self._connection_lock:
            self._ensure_open()
            self._commit_listeners.add(listener)
        changed.set()
        try:
            while True:
                await changed.wait()
                changed.clear()
                self._ensure_open()
                yield None
        finally:
            with self._connection_lock:
                self._commit_listeners.remove(listener)

    def node_change_at(self, revision: int) -> CatalogNodeChange | None:
        """仅返回指定版本的最近一次可投影变更。"""
        with self._connection_lock:
            change = self._last_node_change
            return change if change is not None and change.revision == revision else None

    @staticmethod
    def _bump_generation(connection: sqlite3.Connection) -> None:
        """写事务提交前自增单调 generation（8.1-F）。"""
        cursor = connection.execute(
            "UPDATE catalog_metadata SET generation = generation + 1 "
            "WHERE singleton_id = 1"
        )
        if cursor.rowcount != 1:
            raise CatalogMaintenanceRequiredError(
                "session catalog 缺少 catalog_metadata 单例行，拒绝提交写事务"
                "（库被外部改动，须进入维护模式核对）"
            )

    def _isolate_failed_connection(self, rollback_error: BaseException) -> None:
        self._rollback_failure = rollback_error
        rollback_error.add_note(f"Session catalog 回滚位置: {self.database_path}")
        self.close()

    def current_generation(self) -> int:
        """返回 catalog 当前单调 generation（备份/一致性快照的版本锚点）。"""
        with self.read_transaction() as connection:
            row = connection.execute(
                "SELECT generation FROM catalog_metadata WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                error = CatalogMaintenanceRequiredError(
                    "session catalog 缺少 catalog_metadata 单例行（库被外部改动，"
                    f"须进入维护模式核对）: path={self.database_path}"
                )
                raise CatalogMaintenanceRequiredError(failure_detail(
                    error, stage="catalog-generation",
                    label="session catalog 缺少 catalog_metadata 单例行，须进入维护模式核对: "
                    "artifact=session_catalog, coordinate=generation",
                )) from error
            return int(row[0])

    def current_navigation_revision(self) -> int:
        """返回由真实 nodes 行变化推进的导航 revision。"""
        with self.read_transaction() as connection:
            row = connection.execute(
                "SELECT navigation_revision FROM catalog_metadata "
                "WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                error = CatalogMaintenanceRequiredError(
                    "session catalog 缺少 navigation revision 记录，"
                    f"须进入维护模式核对: path={self.database_path}"
                )
                raise CatalogMaintenanceRequiredError(failure_detail(
                    error, stage="catalog-navigation-revision",
                    label="session catalog 缺少 navigation revision 记录，须进入维护模式核对: "
                    "artifact=session_catalog",
                )) from error
            return int(row[0])

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """单个读事务：多语句读共享同一快照。

        R18-3：事务全程持有连接串行锁（语义同 ``write_transaction``），
        跨线程读/写/读在共享连接上完全串行，不再交叠。

        公开入口：只读单事务快照，不推进 generation。
        """
        with self._connection_lock:
            self._ensure_open()
            with sqlite_transaction(
                self._connection, begin=lambda: self._connection.execute("BEGIN DEFERRED"),
                isolate_connection=self._isolate_failed_connection,
            ) as connection:
                yield connection
