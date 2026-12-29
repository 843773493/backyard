"""per-session ``session-control.sqlite`` 的最小基础设施（facade）。

原先的单文件 ``session_control_store.py`` 已按垂直链路拆入本包：thread creation
record（``thread_creation_record.py``）、创建发布与终结（``thread_creation_
publish.py``）、初始 execution intent（``execution_intent.py``）、collaboration
成员账本（``collaboration.py``）、当前 schema 初始化（``_schema.py``），
共用 SQL 常量收敛在 ``sql.py``，GraphBinding 行投影位于 ``contracts.py``。

本 facade 只保留 ``SessionControlStore`` 的类声明（四个既有 mixin + 五个新
mixin）与连接生命周期方法（``__init__``/``connection``/``close``/
``_ensure_open``/``_begin_immediate``/``_write_transaction``/``read_transaction``/``_connect``），
并按原名再导出模块级公开符号，对外契约与导入路径保持不变：
``app.core.session_control_store.SessionControlStore``。

错误分类约定沿用 ``session_catalog_store.py``：``TypeError`` 输入类型错误、
``ValueError`` 输入形态非法、``KeyError`` 目标行不存在、``RuntimeError`` 语义
冲突。连接约定：WAL、``foreign_keys``、``busy_timeout``、``sqlite3.Row``、
未知 ``PRAGMA user_version`` 时 fail-closed 拒绝打开。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from app.core.filesystem import native_io_path
from app.core.identifier import validate_thread_id as validate_thread_id
from app.core.session_control_communication_ledger.communication_ledger import (
    CommunicationInboxRecord,
    CommunicationLedgerMixin,
    CommunicationOutboxRecord,
    derive_communication_admission_identity,
)
from app.core.session_control_operation_lease.operation_lease import (
    OperationLeaseMixin,
)
from app.core.session_control_primitives import (
    SHA256_HEX_PATTERN as SHA256_HEX_PATTERN,
)
from app.core.session_control_primitives import (
    validate_thread_creation_key as validate_thread_creation_key,
)
from app.core.session_control_store._schema import SchemaInitMixin
from app.core.session_control_store.background_mailbox import BackgroundMailboxMixin
from app.core.session_control_store.background_work import BackgroundWorkMixin
from app.core.session_control_store.collaboration import (
    CollaborationMixin,
)
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutMixin,
    CollaborationFanoutRecord,
)
from app.core.session_control_store.contracts import (
    ThreadGraphBindingRecord as ThreadGraphBindingRecord,
)
from app.core.session_control_store.execution_intent import (
    ExecutionIntentMixin,
    ThreadExecutionIntent,
    compute_initial_execution_binding_preimage_hash,
    derive_initial_execution_identity,
)
from app.core.session_control_store.thread_creation_publish import (
    ThreadCreationPublishMixin,
)
from app.core.session_control_store.thread_creation_record import (
    _INITIAL_STATE_VALUES as _INITIAL_STATE_VALUES,
)
from app.core.session_control_store.thread_creation_record import (
    ThreadCreationRecord,
    ThreadCreationRecordMixin,
)
from app.core.session_control_thread_catalog.thread_catalog import (
    ThreadCatalogMixin,
)
from app.core.session_control_thread_catalog.thread_catalog import (
    validate_thread_relative_locator as validate_thread_relative_locator,
)
from app.core.session_control_thread_owner_binding.thread_owner_binding import (
    ThreadOwnerBinding,
    ThreadOwnerBindingMixin,
)
from app.core.sqlite_state import (
    SQLITE_BUSY_TIMEOUT_MS,
    sqlite_file_uri,
    sqlite_transaction,
    validate_resolved_sqlite_path_budget,
)

__all__ = [
    "CommunicationInboxRecord",
    "CommunicationOutboxRecord",
    "SessionControlSchemaVersionError",
    "SessionControlStore",
    "ThreadCreationRecord",
    "ThreadExecutionIntent",
    "ThreadGraphBindingRecord",
    "ThreadOwnerBinding",
    "compute_initial_execution_binding_preimage_hash",
    "derive_communication_admission_identity",
    "derive_initial_execution_identity",
]

logger = logging.getLogger(__name__)


def _store_failure(path: object, stage: str, reason: str, error: BaseException | None = None) -> str:
    detail = f"{reason}: artifact=session_control, stage={stage}"
    if error is not None:
        detail += f", error_type={type(error).__name__}"
        for name in ("errno", "winerror", "sqlite_errorcode", "sqlite_errorname"):
            value = getattr(error, name, None)
            if value is not None:
                detail += f", {name}={value}"
    logger.error("%s; path=%s", detail, path, exc_info=error)
    return detail


# 同一 Session 的不同控制库句柄共享提交信号；观察不创建数据库或周期读取。
_commit_observers: dict[tuple[Path, str | None, str | None], set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
_commit_observers_lock = threading.RLock()


@dataclass
class _DirectoryObservation:
    generation: str = field(default_factory=lambda: uuid4().hex)
    revision: int = 0
    pending: dict[tuple[asyncio.AbstractEventLoop, asyncio.Event], set[str] | None] = field(default_factory=dict)

    def publish(self, affected: tuple[str, ...] | None) -> None:
        self.revision += 1
        for listener, pending in self.pending.items():
            if pending is None:
                continue
            if not pending:
                loop, changed = listener
                loop.call_soon_threadsafe(changed.set)
            if affected and len(affected) <= 128:
                pending.update(affected)
                if len(pending) <= 128:
                    continue
            self.pending[listener] = None


_directories: dict[tuple[Path, str], _DirectoryObservation] = {}


class SessionControlSchemaVersionError(RuntimeError):
    """当前 owner 无法打开该版本；调用方不得当作空库使用。"""


class SessionControlStore(
    CollaborationFanoutMixin,
    BackgroundWorkMixin,
    BackgroundMailboxMixin,
    CommunicationLedgerMixin,
    OperationLeaseMixin,
    ThreadCatalogMixin,
    ThreadOwnerBindingMixin,
    ThreadCreationRecordMixin,
    ThreadCreationPublishMixin,
    CollaborationMixin,
    SchemaInitMixin,
    ExecutionIntentMixin,
):
    """单 session 控制库：thread catalog（main + child）+ lifecycle fence
    + thread creation record / execution intent journal / 通用 operation
    lease（2.3-E）/ 跨 Session 通信 outbox+inbox ledger（D5）。

    构造时创建 database_path 父目录并幂等建表；``user_version`` 只接受
    全新库0与当前版本。旧生成数据在任何 journal/WAL 设置前显式拒绝，
    不迁移、不回填；thread_catalog 保存创建时的 GraphBinding。
    """

    SCHEMA_VERSION: Annotated[
        int,
        "backyard.version:session.control.sqlite",
        "backyard.contract-files:_schema.py",
        "backyard.contract-files:migrations/*.sql",
        "backyard.contract-files:/app/core/session_control_*/migrations/*.sql",
    ] = 34

    def __init__(self, database_path: Path, *, read_only: bool = False) -> None:
        if not isinstance(database_path, Path):
            raise TypeError(_store_failure(database_path, "input", "database_path 必须是 Path"))
        self.database_path = database_path
        self._read_only = read_only
        self._collaboration_notifications: list[int] = []
        self._collaboration_publication: Callable[[CollaborationFanoutRecord], None] | None = None
        self._collaboration_maintenance: Callable[[], None] | None = None
        self._publication_lock = threading.RLock()
        self._closed = True
        self._rollback_failure: BaseException | None = None
        stage = "resolve"
        try:
            self.database_path = database_path.expanduser().resolve()
            stage = "path_budget"
            validate_resolved_sqlite_path_budget(self.database_path)
            if not read_only:
                stage = "directory"
                native_io_path(self.database_path.parent).mkdir(parents=True, exist_ok=True)
            stage = "connect"
            self._connect()
            if not read_only:
                stage = "schema_initialize"
                self._initialize()
        except BaseException as error:
            reported = error
            if isinstance(error, (OSError, sqlite3.Error)):
                detail = _store_failure(self.database_path, stage, "session control 原生访问失败", error)
                if isinstance(error, OSError):
                    reported = type(error)(error.errno, detail, None, getattr(error, "winerror", None))
                else:
                    reported = type(error)(detail)
                    for name in ("sqlite_errorcode", "sqlite_errorname"):
                        if hasattr(error, name):
                            setattr(reported, name, getattr(error, name))
            elif stage == "resolve" and isinstance(error, RuntimeError):
                reported = RuntimeError(_store_failure(self.database_path, stage, "session control 路径解析失败", error))
            try:
                self.close()
            except BaseException as close_error:  # noqa: BLE001 - 构造与回收失败均须保留。
                reported.add_note(_store_failure(self.database_path, "close", "session control 构造失败后的连接关闭失败", close_error))
            if reported is error:
                raise
            raise reported from error

    # ------------------------------------------------------------------
    # 连接与 schema
    # ------------------------------------------------------------------

    @property
    def connection(self) -> sqlite3.Connection:
        """底层连接，仅供诊断与测试直接注入使用；生产写入走本类方法。"""
        self._ensure_open()
        return self._connection

    def close(self) -> None:
        """关闭底层连接；重复 close 是幂等 no-op。"""
        with self._publication_lock:
            if self._closed:
                return
            self._connection.close()
            self._closed = True

    def _ensure_open(self) -> None:
        if self._rollback_failure is not None:
            raise RuntimeError(_store_failure(
                self.database_path, "rollback", "session control store 回滚失败，已关闭业务访问",
                self._rollback_failure,
            )) from self._rollback_failure
        if self._closed:
            raise RuntimeError(_store_failure(self.database_path, "access", "session control store 已关闭"))

    def bind_collaboration_publication(
        self, callback: Callable[[CollaborationFanoutRecord], None] | None, publication_lock,
    ) -> None:
        """writer 与 Registry capture 共用发布锁；通知只镜像已提交 fanout。"""
        if self._connection.in_transaction:
            raise RuntimeError("不能在活动事务中替换 collaboration publication")
        self._collaboration_publication = callback
        self._publication_lock = publication_lock

    def bind_collaboration_maintenance(self, register: Callable[[], None] | None) -> None:
        self._collaboration_maintenance = register

    def schedule_collaboration_maintenance(self) -> None:
        # 先登记再提交。回滚留下的待办由维护按账本事实结算。
        if self._collaboration_maintenance is not None:
            self._collaboration_maintenance()

    def _notify_committed(self, *, thread_id: str | None = None) -> None:
        self.notify_change(self.database_path, thread_id=thread_id)

    @staticmethod
    def directory_position(database_path: Path, topic: str) -> tuple[str, int]:
        """未订阅的快照没有可复用的连续性证明。"""
        with _commit_observers_lock:
            observed = _directories.get((database_path.resolve(), topic))
            return (observed.generation, observed.revision) if observed else ("unobserved", 0)

    @staticmethod
    def notify_change(database_path: Path, *, thread_id: str | None = None, topic: str | None = None,
                      affected: tuple[str, ...] | None = None) -> None:
        """同一观察期内只保留每个读者尚未消费的有界变化集。"""
        with _commit_observers_lock:
            if thread_id is None and topic is not None and (observed := _directories.get((database_path, topic))):
                observed.publish(affected)
            for loop, changed in _commit_observers.get((database_path, thread_id, topic), ()):
                loop.call_soon_threadsafe(changed.set)

    @classmethod
    def notify_thread_directory_change(cls, database_path: Path, *, affected: tuple[str, ...] | None = None) -> None:
        """目录版本同时影响清单和每个打开的 Thread 选择快照。"""
        path = database_path.resolve()
        with _commit_observers_lock:
            for topic in ("child_threads", "teams"):
                cls.notify_change(path, topic=topic, affected=affected)
            for (owner, thread_id, topic) in _commit_observers:
                if owner == path and topic is None:
                    cls.notify_change(path, thread_id=thread_id)

    @staticmethod
    async def directory_changes(database_path: Path, topic: str) -> AsyncIterator[tuple[str, int | None, int, list[str] | None]]:
        path = database_path.resolve()
        loop, changed = asyncio.get_running_loop(), asyncio.Event()
        listener = loop, changed
        with _commit_observers_lock:
            observed = _directories.setdefault((path, topic), _DirectoryObservation())
            observed.pending[listener] = set()
            revision = observed.revision
        try:
            yield observed.generation, None, revision, None
            while True:
                await changed.wait()
                changed.clear()
                with _commit_observers_lock:
                    previous, revision = revision, observed.revision
                    affected = observed.pending[listener]
                    observed.pending[listener] = set()
                yield observed.generation, previous, revision, sorted(affected) if affected is not None else None
        finally:
            with _commit_observers_lock:
                del observed.pending[listener]
                if not observed.pending:
                    del _directories[path, topic]

    @classmethod
    async def changes(cls, database_path: Path, *, thread_id: str | None = None, topic: str | None = None) -> AsyncIterator[None]:
        key = database_path.resolve(), thread_id, topic
        loop, changed = asyncio.get_running_loop(), asyncio.Event()
        listener = loop, changed
        with _commit_observers_lock:
            _commit_observers.setdefault(key, set()).add(listener)
        try:
            yield None
            while True:
                await changed.wait()
                changed.clear()
                yield None
        finally:
            with _commit_observers_lock:
                listeners = _commit_observers[key]
                listeners.remove(listener)
                if not listeners:
                    del _commit_observers[key]

    def _begin_immediate(self) -> None:
        """开启写事务（BEGIN IMMEDIATE），锁冲突转明确领域错误。

        本库只持一条共享连接，但同一 session 库可能被多个进程同时打开
        （resolver / worker / 删除流各持一份）；跨进程写竞争超过
        ``SQLITE_BUSY_TIMEOUT_MS`` 时 sqlite3 抛裸 ``OperationalError:
        database is locked``。此处公开逻辑位置、原生错误码与等待时长，
        数据库原生路径和异常原件留在诊断日志。

        不变量：不可重入。嵌套调用会在外层事务内再 BEGIN，本方法在
        进入前响亮失败，避免 sqlite3 的 "cannot start a transaction
        within a transaction"（详见 ``_write_transaction``）。
        """
        self._ensure_open()
        if self._read_only:
            raise RuntimeError("只读 operation replay 控制库禁止写事务")
        if self._connection.in_transaction:
            raise RuntimeError(_store_failure(self.database_path, "BEGIN IMMEDIATE",
                "session control 写事务嵌套：_begin_immediate 不可重入"
                "（外层事务未结束，内层 BEGIN IMMEDIATE 会破坏事务边界）",
            ))
        try:
            self._connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            waited_ms = int(
                self._connection.execute("PRAGMA busy_timeout").fetchone()[0]
            )
            reason = "session control 获取写事务失败"
            if getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                reason += f"：另一个进程持有写锁，等待 {waited_ms}ms 后仍被占用（fail loud）"
            raise RuntimeError(_store_failure(self.database_path, "BEGIN IMMEDIATE", reason, error)) from error

    @contextmanager
    def _write_transaction(
        self, *, notify: bool = True, changed_threads: list[str] | None = None,
        on_publication_error: Callable[[Exception], None] | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """在同一发布锁内结算写事务并通知已提交的协作记录。"""
        with self._publication_lock:
            with sqlite_transaction(
                self._connection, begin=self._begin_immediate,
                isolate_connection=self._isolate_failed_connection,
            ) as connection:
                try:
                    before = connection.total_changes
                    yield connection
                    revisions = tuple(self._collaboration_notifications)
                    changed = connection.total_changes != before
                finally:
                    self._collaboration_notifications.clear()
            try:
                self._publish_committed(revisions, notify=notify)
                if changed_threads and changed:
                    self.notify_change(self.database_path, topic="child_threads", affected=tuple(changed_threads))
            except Exception as error:
                if on_publication_error is None:
                    raise
                on_publication_error(error)

    def _publish_committed(self, revisions: tuple[int, ...], *, notify: bool) -> None:
        failure: BaseException | None = None
        if revisions:
            self.notify_change(self.database_path, topic="teams")
        if notify:
            try:
                self._notify_committed()
            except BaseException as error:  # noqa: BLE001 — 观察失败后仍交付已提交协作记录。
                error.add_note("Session control 已提交，提交后观察通知失败")
                failure = error
        if self._collaboration_publication is not None:
            for revision in revisions:
                try:
                    self._collaboration_publication(self.get_collaboration_fanout(revision))
                except BaseException as error:  # noqa: BLE001 — 保留首错并继续通知其余已提交记录。
                    stage = f"Session control 已提交，协作发布失败: revision={revision}"
                    if failure is None:
                        error.add_note(stage)
                        failure = error
                    else:
                        failure.add_note(f"{stage}: {error!r}")
        if failure is not None:
            raise failure

    def _isolate_failed_connection(self, rollback_error: BaseException) -> None:
        self._rollback_failure = rollback_error
        self.close()

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """单个只读事务：多语句读取共享同一 SQLite 快照。"""
        with self._publication_lock:
            self._ensure_open()
            if self._connection.in_transaction:
                raise RuntimeError(_store_failure(self.database_path, "BEGIN DEFERRED",
                    "session control 读事务嵌套：read_transaction 不可重入",
                ))
            with sqlite_transaction(
                self._connection, begin=lambda: self._connection.execute("BEGIN DEFERRED"),
                isolate_connection=self._isolate_failed_connection,
            ) as connection:
                yield connection

    def _connect(self) -> None:
        self._connection = sqlite3.connect(
            sqlite_file_uri(self.database_path) + ("?mode=ro" if self._read_only else ""),
            uri=True,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        # 连接创建后立即归构造作用域；配置和建表失败统一由其回收。
        self._closed = False
        self.require_supported_schema()
        connection = self._connection
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        if self._read_only:
            connection.execute("PRAGMA query_only = ON")
            return
        journal_mode = str(
            connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        )
        if journal_mode.lower() != "wal":
            logger.error("session control WAL 拒绝: journal_mode=%r; path=%s", journal_mode, self.database_path)
            raise RuntimeError(_store_failure(self.database_path, "journal_mode", "session control 无法启用 WAL"))

    def require_supported_schema(self) -> None:
        """首次打开与复用只读控制连接时核对相同的版本边界。"""
        self._ensure_open()
        connection = self._connection
        current = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if current not in ((self.SCHEMA_VERSION,) if self._read_only else (0, self.SCHEMA_VERSION)):
            raise SessionControlSchemaVersionError(_store_failure(self.database_path, "schema_version",
                "session control schema 版本不受支持，fail-closed 拒绝打开（旧生成数据不迁移）: "
                f"user_version={current}, supported={self.SCHEMA_VERSION}",
            ))
        if current == 0:
            existing = connection.execute(
                "SELECT name FROM sqlite_schema ORDER BY name LIMIT 1"
            ).fetchone()
            if existing is not None:
                logger.error("session control 非空 v0 schema object=%r; path=%s", existing[0], self.database_path)
                raise RuntimeError(_store_failure(self.database_path, "schema_version",
                    "session control schema 版本不受支持，fail-closed 拒绝非空 v0 库（不迁移或修复）: "
                    f"user_version=0, supported={self.SCHEMA_VERSION}",
                ))
