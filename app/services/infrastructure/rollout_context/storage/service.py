"""单文件 rollout 与 SQLite 权威 checkpoint 状态存储。

本模块故意不提供旧的 ``segment-*.jsonl``、manifest 或 message mutation
兼容层。JSONL 只保存已经稳定的 canonical item；所有 checkpoint、view、
branch、fork 和 projection 状态都保存在同一份 SQLite 中。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import (
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from contextvars import ContextVar
from itertools import pairwise
from pathlib import Path
from typing import Protocol
from weakref import WeakValueDictionary

from app.core.config_migration_guard import (
    ROLLOUT_V84_MIGRATION_JOURNAL,
    ROLLOUT_V85_MIGRATION_JOURNAL,
    ROLLOUT_V86_MIGRATION_JOURNAL,
    ROLLOUT_V91_MIGRATION_JOURNAL,
    ROLLOUT_V92_MIGRATION_JOURNAL,
)
from app.core.path_utils import get_session_path_resolver
from app.core.session_thread_context import require_current_session_thread_owner
from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.session_catalog import SharedForkSegment
from app.services.infrastructure.rollout_context.fork.path_scope import ForkPathScope
from app.services.infrastructure.rollout_context.fork.segment_artifacts import (
    frozen_segment_node,
    read_frozen_prefix,
)
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    catalog_body_validation_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.internal_history import (
    InternalExecutionHistoryMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    RolloutCanonicalReadMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.items import (
    RolloutItemsMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    RolloutProjectionMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_projection_reads import (
    TurnProjectionReadMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_projections import (
    TurnProjectionQueryMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_membership import (
    RolloutViewMembershipMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_sequences import (
    RolloutViewSequenceMixin,
)
from app.services.infrastructure.rollout_context.storage.guards import JsonlPrefix
from app.services.infrastructure.rollout_context.storage.primitives import (
    ExecutionConnections,
    IdleConnections,
    MessageCodec,
    RolloutCheckpointIndex,
    RolloutManifest,
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
    _path_status,
    _RolloutFileLock,
    _RolloutOperationLock,
    _RolloutSQLiteConnection,
)
from app.services.infrastructure.rollout_context.storage.rollout_index_reads import (
    DeferredRolloutUpgrade,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    RolloutMaintenanceOwner,
    reconcile_jsonl_tail,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    DEFERRED_ROLLOUT_SCHEMA_VERSIONS,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    RolloutSerializationMixin,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_text,
    validate_commit_boundary,
)
from app.services.infrastructure.rollout_context.storage.transaction_projections import (
    RolloutTransactionProjectionMixin,
)

_ROLLOUT_FILE_LOCK_TIMEOUT_SECONDS = 10.0
_MAX_RESIDENT_THREADS = 64


class SerializerPort(Protocol):
    """checkpoint 层注入的 typed serializer；storage 不依赖 LangChain。"""

    def dumps_typed(self, value: object) -> tuple[str, bytes]: ...

    def loads_typed(self, value: tuple[str, bytes]) -> object: ...

class RolloutStorage(
    TurnProjectionQueryMixin,
    TurnProjectionReadMixin,
    RolloutItemsMixin,
    RolloutViewMembershipMixin,
    InternalExecutionHistoryMixin,
    RolloutSerializationMixin,
    RolloutTransactionProjectionMixin,
    RolloutProjectionMixin,
    RolloutCanonicalReadMixin,
    RolloutViewSequenceMixin,
):
    """一个会话的单 JSONL canonical message 文件和权威 SQLite。"""

    def __init__(
        self,
        sessions_dir: str | Path,
        *,
        serde: SerializerPort | None = None,
        message_codec: MessageCodec | None = None,
        fork_recovery: Callable[[str, str, str, sqlite3.Connection, Path], None],
        initialize_activation: Callable[[sqlite3.Connection], None],
        register_history_prune: Callable[[str, str], None] | None = None,
    ) -> None:
        self.sessions_dir = Path(sessions_dir).resolve()
        self._path_resolver = get_session_path_resolver(self.sessions_dir)
        self.fork_paths = ForkPathScope(self._path_resolver)
        self._serde = serde
        self._message_codec = message_codec
        self._locks: dict[tuple[str, str], _RolloutOperationLock] = {}
        self._locks_guard = threading.Lock()
        self._jsonl_prefixes: WeakValueDictionary[Path, JsonlPrefix] = WeakValueDictionary()
        self._resident: dict[tuple[str, str], IdleConnections] = {}
        self._execution_connections: ContextVar[ExecutionConnections | None] = ContextVar(
            "rollout_execution_connections", default=None,
        )
        self._active_fork_materializations: set[tuple[str, str, str]] = set()
        self._maintenance_owner = RolloutMaintenanceOwner(self)
        self._fork_recovery = fork_recovery
        self._initialize_activation = initialize_activation
        self._register_history_prune = register_history_prune

    @property
    def workspace_id(self) -> str:
        return self._path_resolver.workspace_id

    def catalog_body_validation_scope(self) -> AbstractContextManager[None]:
        """为单次读取或准入复用正文校验；嵌套步骤共用最外层的有界作用域。"""
        return catalog_body_validation_scope(reuse_existing=True)

    def _codec(self) -> MessageCodec:
        """返回由 checkpoint 组装层注入的消息适配器。"""
        if self._message_codec is None:
            raise RuntimeError(
                "RolloutStorage 未注入 MessageCodec；storage 不能自行导入或构造 LangChain message"
            )
        return self._message_codec


    @staticmethod
    def _session_id_from_owner_scope(thread_id: str) -> str:
        """取显式 LangGraph owner scope 中与 thread_id 绑定的 Session。"""
        return require_current_session_thread_owner(
            langgraph_thread_id=thread_id
        ).session_id

    def _lock(
        self,
        thread_id: str,
        checkpoint_ns: str,
        *,
        session_id: str,
    ) -> _RolloutOperationLock:
        owner_thread_id = self.fork_paths.thread_identity(session_id, thread_id)
        with self._locks_guard:
            key = (session_id, owner_thread_id)
            if key not in self._locks:
                self._locks[key] = _RolloutOperationLock(
                    self.root(session_id, checkpoint_ns, thread_id=owner_thread_id).parent
                    / ".rollout.write.lock",
                    timeout_seconds=_ROLLOUT_FILE_LOCK_TIMEOUT_SECONDS,
                )
            return self._locks[key]


    def root(
        self,
        session_id: str,
        checkpoint_ns: str = "",
        *,
        thread_id: str | None = None,
    ) -> Path:
        """返回该 SessionThread 的 rollout 目录（OpenSpec 8.3 thread-qualified）。

        main 与 child 都位于 catalog 约束的独立 thread node；
        每个 rollout、index.sqlite、rollout.jsonl 与 database_meta 都由精确
        (session_id, thread_id) 独占。checkpoint_ns 不是 owner 维度。
        thread_id 缺省时经 thread catalog 显式解析 main thread。

        显式传入的 Thread 身份由 ForkPathScope 校验，拒绝别名和 Session ID。
        """
        resolved_thread_id = self.fork_paths.thread_identity(session_id, thread_id)
        thread_node = self.fork_paths.thread_node(session_id, resolved_thread_id)
        return thread_node / "rollout"

    def index_path(
        self,
        session_id: str,
        checkpoint_ns: str = "",
        *,
        thread_id: str | None = None,
    ) -> Path:
        return self.root(session_id, checkpoint_ns, thread_id=thread_id) / "index.sqlite"

    def jsonl_path(
        self,
        session_id: str,
        checkpoint_ns: str = "",
        *,
        thread_id: str | None = None,
    ) -> Path:
        return self.root(session_id, checkpoint_ns, thread_id=thread_id) / "rollout.jsonl"

    def read_derived_text(self, session_id: str, thread_id: str, *, output_ids: tuple[str, ...],
                          max_bytes: int, checkpoint_ns: str = "") -> str:
        """按最终输出身份有界读取，拒绝跨执行拼接、乱序和未结算调用。"""
        from app.domain.itemized.hashing import sha256_jcs

        with self.read_connection(session_id, thread_id, checkpoint_ns) as connection:
            rows = connection.execute(
                "SELECT d.execution_id,d.ordinal,length(CAST(d.content AS BLOB)),d.model_call_id FROM json_each(?) ids "
                "JOIN derived_outputs d ON d.output_id=ids.value JOIN executions e ON e.execution_id=d.execution_id "
                "AND e.last_model_call_id=d.model_call_id WHERE e.session_id=? AND e.thread_id=? "
                "AND e.outcome='completed' ORDER BY ids.key",
                (json.dumps(output_ids), session_id, thread_id),
            ).fetchall()
            if (not rows or len(rows) != len(output_ids) or len({row[0] for row in rows}) != 1
                    or any(b[1] != a[1]+1 for a, b in pairwise(rows))):
                raise ValueError("派生结果身份或顺序不匹配")
            if sum(row[2] for row in rows) > max_bytes:
                raise ValueError("派生文本超出结果预算")
            texts = [row[0] for row in connection.execute(
                "SELECT content FROM json_each(?) ids JOIN derived_outputs d ON d.output_id=ids.value ORDER BY ids.key",
                (json.dumps(output_ids),),
            )]
            for identity, (execution, ordinal, _, model), text in zip(output_ids, rows, texts, strict=True):
                if sha256_jcs([session_id, thread_id, execution, model, ordinal, text]) != identity:
                    raise ValueError("派生输出内容与原身份不一致")
            return "".join(texts)

    def observe_jsonl_prefix(self, session_id: str, thread_id: str) -> JsonlPrefix:
        """在采用事务的 Thread 锁内登记，最后一份选集释放后停止观察。"""
        path = self.jsonl_path(session_id, thread_id=thread_id)
        status = path.stat()
        prefix = self._jsonl_prefixes.get(path)
        if prefix is None or not prefix.matches(status):
            prefix = self._jsonl_prefixes[path] = JsonlPrefix(status)
        return prefix

    def bind_thread_runtime(self, session_id: str, thread_id: str, _token: str) -> None:
        # 在原 runtime 取得和卸载回调中串行增删，按工作区限制缓存空闲句柄的 Thread 数。
        key = session_id, thread_id
        if key not in self._resident and len(self._resident) < _MAX_RESIDENT_THREADS:
            self._resident[key] = IdleConnections()
            self._path_resolver.control_access.bind_runtime(session_id)

    async def release_thread_runtime(self, session_id: str, thread_id: str, _generation: int) -> None:
        if (resident := self._resident.pop((session_id, thread_id), None)) is not None:
            try:
                await self._path_resolver.control_access.release_runtime(session_id)
            finally:
                await run_sync_shielded(resident.close)

    @asynccontextmanager
    async def execution_connections(self, session_id: str, thread_id: str) -> AsyncIterator[ExecutionConnections]:
        connections = ExecutionConnections(session_id, thread_id, self._resident.get((session_id, thread_id)))
        token = self._execution_connections.set(connections)
        try:
            async with self._path_resolver.execution_reader(session_id):
                yield connections
        finally:
            self._execution_connections.reset(token)
            await run_sync_shielded(connections.close, connections.resident)

    def _connect(
        self,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        session_id: str,
        read_only: bool = False,
    ) -> _RolloutSQLiteConnection:
        if not isinstance(checkpoint_ns, str):
            raise TypeError("rollout checkpoint_ns 必须是字符串")
        frozen_source = self.fork_paths.source_snapshot(session_id) is not None
        if not read_only and frozen_source:
            raise RuntimeError(
                "fork frozen source snapshot 禁止可写 SQLite 连接: "
                f"session_id={session_id}, thread_id={thread_id}, checkpoint_ns={checkpoint_ns!r}"
            )
        owner_thread_id = self.fork_paths.thread_identity(session_id, thread_id)
        index_path = self.index_path(
            session_id, checkpoint_ns, thread_id=owner_thread_id
        )
        execution = self._execution_connections.get()
        if execution is not None and execution.owner != (session_id, owner_thread_id):
            execution = None
        connection = _RolloutSQLiteConnection.open(
            index_path, read_only=read_only,
            frozen_source=frozen_source,
            execution=execution,
            resident=execution.resident if execution is not None else (
                self._resident.get((session_id, owner_thread_id)) if read_only else None
            ),
        )
        if not read_only:
            try:
                pending = self._has_thread_rollout_journal(index_path) or self._deferred_rollout_version(connection) is not None
            except BaseException:
                connection.close()
                raise
            if pending:
                connection.close()
                self._upgrade_thread_rollout(session_id, owner_thread_id, checkpoint_ns)
                connection = _RolloutSQLiteConnection.open(index_path, read_only=read_only, frozen_source=False)
        connection.sessions_root = self.sessions_dir
        return connection

    @staticmethod
    def _deferred_rollout_version(connection: sqlite3.Connection) -> int | None:
        try:
            row = connection.execute("SELECT schema_version FROM database_meta WHERE singleton_id=1").fetchone()
        except sqlite3.OperationalError as error:
            if str(error) in {"no such table: database_meta", "no such column: schema_version"}:
                return None  # 空库或早期结构由原打开和初始化入口裁决。
            raise
        if row is not None and row[0] in DEFERRED_ROLLOUT_SCHEMA_VERSIONS:
            return row[0]
        return None

    @staticmethod
    def _has_thread_rollout_journal(index: Path) -> bool:
        return any(index.with_name(name).exists() for name in (
            ROLLOUT_V84_MIGRATION_JOURNAL, ROLLOUT_V85_MIGRATION_JOURNAL, ROLLOUT_V86_MIGRATION_JOURNAL,
            ROLLOUT_V91_MIGRATION_JOURNAL, ROLLOUT_V92_MIGRATION_JOURNAL,
        ))

    def _upgrade_thread_rollout(self, session_id: str, thread_id: str, checkpoint_ns: str = "") -> None:
        # 只在旧库首次实际使用时加载维护入口；独占锁内由原计划复核版本和 owner。
        from configs.maintenance.session_history import migrate_thread_rollout

        with self._lock(thread_id, checkpoint_ns, session_id=session_id).migration():
            index = self.index_path(session_id, checkpoint_ns, thread_id=thread_id)
            self.register_history_prune(session_id, thread_id)
            migrate_thread_rollout(self.sessions_dir.parent.parent, index, session_id, thread_id)

    def _rollout_upgrade_pending_under_lock(self, session_id: str, thread_id: str, checkpoint_ns: str) -> bool:
        if self.fork_paths.source_snapshot(session_id) is not None:
            return False
        with self._path_resolver.thread_resolution_scope():
            index = self.index_path(session_id, checkpoint_ns, thread_id=thread_id)
            if not index.exists():
                return False
            with self._connect(
                thread_id, checkpoint_ns, session_id=session_id, read_only=True,
            ) as connection:
                return self._has_thread_rollout_journal(index) or self._deferred_rollout_version(connection) is not None

    def thread_rollout_upgrade_pending(self, session_id: str, thread_id: str, checkpoint_ns: str = "") -> bool:
        lock = self.read_lock(session_id, thread_id, checkpoint_ns)
        lock.acquire()
        try:
            return self._rollout_upgrade_pending_under_lock(session_id, thread_id, checkpoint_ns)
        finally:
            lock.release()

    @asynccontextmanager
    async def read_lease(
        self, session_id: str, thread_id: str, checkpoint_ns: str, *, allow_unmaterialized: bool,
        with_snapshot: bool = False,
    ) -> AsyncIterator[RolloutReadSnapshot | None]:
        try:
            lock = self.read_lock(session_id, thread_id, checkpoint_ns)
        except RolloutNotMaterializedError:
            if not allow_unmaterialized:
                raise
            yield None
            return
        for upgraded in (False, True):
            if upgraded:
                # 必须先释放共享锁，让独占转换和同步首读使用同一条队列。
                await run_sync_shielded(self._upgrade_thread_rollout, session_id, thread_id, checkpoint_ns)
            async with lock:
                snapshot = None
                if with_snapshot:
                    # 同一 Task 重入读锁。直接由快照的只读事务判定升级，不再为探测另开库。
                    try:
                        snapshot = self._maintenance_owner._open_read_snapshot(session_id, thread_id, checkpoint_ns)
                    except DeferredRolloutUpgrade:
                        if upgraded:
                            raise
                        continue
                elif not upgraded and await run_sync_shielded(
                    self._rollout_upgrade_pending_under_lock, session_id, thread_id, checkpoint_ns,
                ):
                    continue
                with snapshot or nullcontext():
                    yield snapshot
                return

    @contextmanager
    def write_connection(
        self, session_id: str, thread_id: str, checkpoint_ns: str = "",
        *, history_prune: bool = False, append_only: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        """普通写入只核当前边界；首次建库、崩溃恢复和完整审计由 initialize 负责。"""
        session_id = strict_text(session_id, field="session_id")
        thread_id = self.fork_paths.thread_identity(session_id, strict_text(thread_id, field="thread_id"))
        checkpoint_ns = strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        with (
            self._lock(thread_id, checkpoint_ns, session_id=session_id) as lock,
            self._path_resolver.thread_resolution_scope(),
        ):
            root = self.root(session_id, checkpoint_ns, thread_id=thread_id)
            if self._is_removed_rollout_layout(root):
                raise RuntimeError("rollout 使用了已移除的旧布局")
            index = root / "index.sqlite"
            if (index_status := _path_status(index)) is None or index_status.st_size == 0:
                self.initialize(session_id, checkpoint_ns, thread_id=thread_id)
            with self._connect(thread_id, checkpoint_ns, session_id=session_id) as connection:
                # 在同一快照核对格式、归属、提交边界和命名空间。下方原有提交释放读锁，
                # 调用方仍自行开启写事务，避免逐条 SELECT 重新取得 WAL 读锁。
                connection.execute("BEGIN")
                self._require_current_rollout_format(connection)
                self._maintenance_owner._validate_open_schema(connection, index)
                meta = connection.execute(
                    "SELECT session_id, thread_id, database_state FROM database_meta WHERE singleton_id = 1"
                ).fetchone()
                if meta is None or meta[:2] != (session_id, thread_id):
                    raise RuntimeError(f"thread_owner_rollout_mismatch: rollout owner 不一致: {meta}")
                if meta[2] != "active":
                    raise RuntimeError(f"recovery_required: rollout SQLite 状态不可写入: {meta[2]}")
                jsonl = root / "rollout.jsonl"
                body = _path_status(jsonl)
                if body is None or not stat.S_ISREG(body.st_mode):
                    raise RuntimeError(f"rollout.jsonl 不是安全普通文件: {jsonl}")
                size = body.st_size
                offset = validate_commit_boundary(connection, size)
                # 普通写入不截断未知尾部；恢复须先完整审计，再按权威边界回收。
                if size != offset:
                    raise RuntimeError(f"recovery_required: rollout.jsonl 存在未恢复尾部: file={size}, committed={offset}")
                if history_prune:
                    self.register_history_prune(session_id, thread_id)
                self._ensure_namespace_state(connection, checkpoint_ns, utc_now_text())
                connection.commit()
                if append_only and connection.execution is not None:
                    lock.share_append(connection.execution)
                yield connection

    def register_history_prune(self, session_id: str, thread_id: str) -> None:
        """在原 Thread 写锁或复制发布的独占 Session 锁内登记。"""
        if self._register_history_prune is not None:
            self._register_history_prune(session_id, thread_id)

    @contextmanager
    def read_connection(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
        stable_metadata: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        """复用严格快照；writer 可借用自己已持锁的事务连接。"""
        if snapshot is not None:
            if connection is not None:
                raise ValueError("读取不能同时指定 snapshot 和 connection")
            if (snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns) != (
                session_id, thread_id, checkpoint_ns,
            ):
                raise ValueError("read snapshot 与目标 rollout 不一致")
            if snapshot.sessions_root != self.sessions_dir:
                raise ValueError("read snapshot 与目标 rollout 工作区不一致")
            yield snapshot.connection
        elif connection is not None:
            if isinstance(connection, _RolloutSQLiteConnection) and connection.sessions_root != self.sessions_dir:
                raise ValueError("借用的 connection 与目标 rollout 工作区不一致")
            self._require_current_rollout_format(connection)
            owner = connection.execute(
                "SELECT session_id, thread_id FROM database_meta WHERE singleton_id = 1"
            ).fetchone()
            if owner != (session_id, thread_id):
                raise ValueError("借用的 writer connection 与目标 rollout owner 不一致")
            yield connection
        else:
            # 定位与正文读取属于同次操作；共用已验证目录，退出后下一次读取重新校验。
            with self._path_resolver.thread_resolution_scope(), self._maintenance_owner.open_read_snapshot(
                session_id, thread_id, checkpoint_ns, stable_metadata=stable_metadata,
            ) as owned:
                yield owned.connection

    def backup_index(self, thread_id: str, checkpoint_ns: str='', *, session_id: str, destination: str | Path | None=None) -> Path:
        return self._maintenance_owner.backup_index(thread_id, checkpoint_ns, session_id=session_id, destination=destination)

    def restore_index_backup(self, thread_id: str, backup_path: str | Path, checkpoint_ns: str='', *, session_id: str) -> RolloutReadSnapshot:
        return self._maintenance_owner.restore_index_backup(thread_id, backup_path, checkpoint_ns, session_id=session_id)

    def restore_index_backup_offline(self, thread_id: str, backup_path: str | Path, checkpoint_ns: str='', *, session_id: str) -> RolloutReadSnapshot:
        return self._maintenance_owner.restore_index_backup_offline(thread_id, backup_path, checkpoint_ns, session_id=session_id)

    def _recover_fork_materialization(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        connection: sqlite3.Connection,
        jsonl_path: Path,
    ) -> None:
        self._fork_recovery(
            session_id,
            thread_id,
            checkpoint_ns,
            connection,
            jsonl_path,
        )

    def migrate_schema(self, thread_id: str, *, session_id: str, to_version: int, migration_name: str, migration_sql: str, checkpoint_ns: str='') -> None:
        return self._maintenance_owner.migrate_schema(thread_id, session_id=session_id, to_version=to_version, migration_name=migration_name, migration_sql=migration_sql, checkpoint_ns=checkpoint_ns)


    def _manifest_from_connection(self, connection: sqlite3.Connection, checkpoint_ns: str) -> RolloutManifest:
        return self._maintenance_owner._manifest_from_connection(connection, checkpoint_ns)

    def _namespace_state(self, connection: sqlite3.Connection, checkpoint_ns: str) -> tuple[str, int]:
        return self._maintenance_owner._namespace_state(connection, checkpoint_ns)

    def _ensure_namespace_state(self, connection: sqlite3.Connection, checkpoint_ns: str, timestamp: str) -> None:
        return self._maintenance_owner._ensure_namespace_state(connection, checkpoint_ns, timestamp)

    def _commit_connection(self, connection: sqlite3.Connection) -> None:
        return self._maintenance_owner._commit_connection(connection)

    def reconcile_execution_tail(self, connection: sqlite3.Connection, session_id: str, thread_id: str) -> None:
        """调用方持有 Thread 写锁；实际截断前按初始化入口的规则复核整条提交链。"""
        path = self.jsonl_path(session_id, thread_id=thread_id)
        meta = connection.execute(
            "SELECT session_id,thread_id,database_state,committed_jsonl_offset FROM database_meta WHERE singleton_id=1",
        ).fetchone()
        if meta is None or meta[:3] != (session_id, thread_id, "active"):
            raise RuntimeError("source-mismatch: 执行尾部恢复缺少活动 Thread 归属")
        offset = meta[3]
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"rollout.jsonl 不是安全普通文件: {path}")
        if path.stat().st_size == offset:
            return
        self._require_current_rollout_format(connection)
        self._validate_commit_offsets(connection, path, validate_jsonl_items=False)
        reconcile_jsonl_tail(path, offset)

    def _is_removed_rollout_layout(self, root: Path) -> bool:
        return self._maintenance_owner._is_removed_rollout_layout(root)

    def _validate_schema_state(self, connection: sqlite3.Connection) -> None:
        return self._maintenance_owner._validate_schema_state(connection)

    def _validate_commit_offsets(self, connection: sqlite3.Connection, jsonl_path: Path, *, validate_jsonl_items: bool=True) -> None:
        return self._maintenance_owner._validate_commit_offsets(connection, jsonl_path, validate_jsonl_items=validate_jsonl_items)

    def read_lock(self, session_id: str, thread_id: str, checkpoint_ns: str='') -> _RolloutFileLock:
        return self._maintenance_owner.read_lock(session_id, thread_id, checkpoint_ns)

    def open_read_snapshot(
        self, session_id: str, thread_id: str, checkpoint_ns: str | None = "", *,
        validate_integrity: bool = False, allow_damaged_locator: bool = True, active_prefix: bool = False,
    ) -> RolloutReadSnapshot:
        return self._maintenance_owner.open_read_snapshot(
            session_id, thread_id, checkpoint_ns,
            validate_integrity=validate_integrity, allow_damaged_locator=allow_damaged_locator, active_prefix=active_prefix,
        )

    def fork_history_segments(self, session_id: str, thread_id: str) -> tuple[SharedForkSegment, ...]:
        source = self.fork_paths.source_snapshot(session_id)
        prepared = self.fork_paths.prepared_target(session_id)
        if source is None and (prepared is None or prepared.thread_id != thread_id):
            prefix = self._path_resolver.shared_fork_prefix(session_id, thread_id)
            if prefix is not None:
                return prefix.segments
        return read_frozen_prefix(self.root(session_id, thread_id=thread_id), thread_id=thread_id)

    def fork_source_view_is_inherited(self, session_id: str, thread_id: str, view_id: str | None) -> bool:
        return view_id is not None and any(
            segment.view_id == view_id for segment in self.fork_history_segments(session_id, thread_id)
        )

    @contextmanager
    def open_frozen_fork_snapshot(
        self, session_id: str, segment: SharedForkSegment,
    ) -> Iterator[tuple[RolloutReadSnapshot, int]]:
        """读冻结回执指定的物理段，历史和请求组装共用同一 view 核验。"""
        if segment.copy_thread_id is None:
            source = self.open_read_snapshot(session_id, segment.thread_id)
        else:
            root = self.root(session_id, thread_id=segment.copy_thread_id)
            original_session_id = segment.original_session_id
            if original_session_id is None:
                raise ValueError("独立副本的冻结段缺少原始 Session 身份")
            with self.fork_paths.fork_source_snapshot_scope(
                session_id=original_session_id, thread_id=segment.thread_id,
                captured_root=frozen_segment_node(root, segment),
            ):
                source = self.open_read_snapshot(original_session_id, segment.thread_id)
            source.frozen_copy = True
        with source:
            row = source.connection.execute(
                "SELECT head_message_sequence FROM context_views WHERE view_id=?", (segment.view_id,),
            ).fetchone()
            if row is None or source.rollout_id != segment.rollout_id:
                raise RuntimeError(f"Fork 冻结段的来源 Rollout 或 view 不一致: {segment.thread_id}/{segment.view_id}")
            yield source, row[0]

    def _shared_fork_retains_view(self, connection: sqlite3.Connection, view_id: str) -> bool:
        session_id, thread_id = connection.execute(
            "SELECT session_id,thread_id FROM database_meta WHERE singleton_id=1",
        ).fetchone()
        prepared = self.fork_paths.prepared_target(session_id)
        if (prepared is not None and prepared.thread_id == thread_id
                or self.fork_paths.source_snapshot(session_id) is not None):
            return False
        return any(
            segment.view_id == view_id
            for segment in self._path_resolver.retained_shared_fork_segments(session_id, thread_id)
        )

    def validate_index(self, session_id: str, thread_id: str, checkpoint_ns: str='') -> RolloutReadSnapshot:
        return self._maintenance_owner.validate_index(session_id, thread_id, checkpoint_ns)

    def main_thread_id(self, session_id: str) -> str:
        return self.fork_paths.main_thread_id(session_id)

    def repair_index(self, thread_id: str, checkpoint_ns: str='', *, session_id: str, manifest: RolloutManifest | None=None) -> None:
        return self._maintenance_owner.repair_index(thread_id, checkpoint_ns, session_id=session_id, manifest=manifest)

    def _append_records_transaction(
        self, connection: sqlite3.Connection, thread_id: str, checkpoint_ns: str,
        items: Sequence[CanonicalItemRecord], *, session_id: str, commit_kind: str,
        commit_mode: str | None = None, outcome: str | None = None,
        metadata: Mapping[str, object] | None = None, subject_id: str | None = None,
        idempotency_key: str | None = None, begin_transaction: bool = True,
        timestamp: str | None = None,
    ) -> tuple[int, int]:
        return self._maintenance_owner._append_records_transaction(
            connection, thread_id, checkpoint_ns, items, session_id=session_id,
            commit_kind=commit_kind, commit_mode=commit_mode, outcome=outcome,
            metadata=metadata, subject_id=subject_id, idempotency_key=idempotency_key,
            begin_transaction=begin_transaction, timestamp=timestamp,
        )

    def _checkpoint_index(self, row: Sequence[object]) -> RolloutCheckpointIndex:
        return self._maintenance_owner._checkpoint_index(row)

    def rollout_id(self, thread_id: str, checkpoint_ns: str='', *, session_id: str) -> str:
        return self._maintenance_owner.rollout_id(thread_id, checkpoint_ns, session_id=session_id)

    def _existing_index_connection(self, thread_id: str, checkpoint_ns: str, *, session_id: str) -> Iterator[sqlite3.Connection]:
        return self._maintenance_owner._existing_index_connection(thread_id, checkpoint_ns, session_id=session_id)

    def initialize(self, session_id: str, checkpoint_ns: str='', *, thread_id: str | None=None, validate_jsonl_items: bool=False) -> RolloutManifest:
        return self._maintenance_owner.initialize(session_id, checkpoint_ns, thread_id=thread_id, validate_jsonl_items=validate_jsonl_items)

    def initialize_empty_source(self, session_id: str, thread_id: str, checkpoint_ns: str) -> None:
        """显式选择新 Thread 为来源时物化真实空视图。"""
        try:
            self.read_lock(session_id, thread_id, checkpoint_ns)
        except RolloutNotMaterializedError:
            with self._lock(thread_id, checkpoint_ns, session_id=session_id):
                root = self.root(session_id, checkpoint_ns, thread_id=thread_id)
                if not root.exists() and not root.is_symlink():
                    self.initialize(session_id, checkpoint_ns, thread_id=thread_id)

    def _rollout_id(
        self, session_id: str, *, thread_id: str, checkpoint_ns: str
    ) -> str:
        return (
            "rollout-"
            + hashlib.sha256(
                str(self.root(session_id, checkpoint_ns, thread_id=thread_id)).encode()
            ).hexdigest()[:24]
        )
