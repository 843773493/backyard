"""rollout 的 schema 迁移、启动自检与维护协调；备份/恢复和索引各归既有 owner。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from app.core.failures import failure_detail
from app.core.hashing import sha256_hex as _hash_bytes
from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql
from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.errors import FormatDispatchError
from app.services.infrastructure.rollout_context.storage import (
    schema as storage_version,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    rebuild_checkpoint_rewind_indexes,
)
from app.services.infrastructure.rollout_context.storage.format_dispatch import (
    require_current_rollout_format,
)
from app.services.infrastructure.rollout_context.storage.migrations.v19_sqlite_to_v20_sqlite import (
    validate_legacy_channel_values,
)
from app.services.infrastructure.rollout_context.storage.migrations.v21_sqlite_to_v22_sqlite import (
    migrate_assembly_content,
)
from app.services.infrastructure.rollout_context.storage.migrations.v22_sqlite_to_v23_sqlite import (
    migrate_members,
)
from app.services.infrastructure.rollout_context.storage.migrations.v27_sqlite_to_v28_sqlite import (
    migrate_team_source_observations,
)
from app.services.infrastructure.rollout_context.storage.migrations.v29_sqlite_to_v30_sqlite import (
    migrate_response_outlines,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutManifest,
    _storage_failure,
    _storage_io,
)
from app.services.infrastructure.rollout_context.storage.rollout_index_reads import (
    RolloutIndexMixin,
)
from app.services.infrastructure.rollout_context.storage.rollout_offline_restore import (
    RolloutOfflineRestoreMixin,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ASSEMBLY_CONTENT_SCHEMA_SQL,
    CHECKPOINT_REWIND_SCHEMA_SQL,
    EXECUTION_PAUSE_SCHEMA_SQL,
    EXECUTION_QUEUE_SCHEMA_SQL,
    EXECUTION_SCHEDULING_MIGRATION_SQL,
    MESSAGES_VERSION_MIGRATION_SQL,
    RESPONSE_OUTLINE_MIGRATION_SQL,
    SKILL_SELECTION_MIGRATION_SQL,
    TEAM_OBSERVATIONS_MIGRATION_SQL,
    VIEW_CREATION_MIGRATION_SQL,
    VIEW_MEMBERSHIP_MIGRATION_SQL,
    ensure_fork_indexes,
    ensure_query_indexes,
    initialize_rollout_schema,
)
from app.services.infrastructure.rollout_context.storage.schema_channel_versions import (
    CHANNEL_VALUES_MIGRATION_SQL,
)
from app.services.infrastructure.rollout_context.storage.schema_upgrade import (
    execute_atomic_schema_sql,
    validate_schema_journal,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_text,
)
from app.services.infrastructure.rollout_context.storage.transaction_projections import (
    RolloutTransactionProjectionMixin,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        _RolloutOperationLock,
    )

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

def reconcile_jsonl_tail(path: Path, committed_offset: int) -> None:
    """只按 SQLite committed offset 清理崩溃尾部，不扫描尾部猜测记录。"""
    committed_offset = strict_non_negative_int(
        committed_offset, field="database_meta.committed_jsonl_offset"
    )
    with _storage_io(path, "rollout JSONL 尾部恢复失败", "tail_reconciliation", artifact="rollout_jsonl"):
        if not path.is_file():
            raise _storage_failure(path, RuntimeError("committed JSONL 文件不存在"), "tail_reconciliation", artifact="rollout_jsonl")
        file_size = path.stat().st_size
        if file_size < committed_offset:
            raise RuntimeError(
                "rollout.jsonl 小于 SQLite committed offset: "
                f"file={file_size}, committed={committed_offset}"
            )
        if file_size == committed_offset:
            return
        with path.open("r+b") as stream:
            stream.truncate(committed_offset)
            stream.flush()
            os.fsync(stream.fileno())


__all__ = ["RolloutMaintenanceOwner"]


def migrate_schema_snapshot(
    connection: sqlite3.Connection, *, current_version: int, to_version: int,
    migration_name: str, migration_sql: str, jsonl_path: Path,
    transaction_id: str, timestamp: str,
) -> None:
    """在调用方持有的候选事务内沿唯一 SQL／审计合同执行一阶迁移。"""
    checksum = _hash_bytes(migration_sql.encode("utf-8"))
    migration_cursor = connection.execute(
        "INSERT INTO schema_migrations(from_version, to_version, migration_name, migration_checksum, status, started_at) VALUES (?, ?, ?, ?, 'started', ?)",
        (
            current_version,
            to_version,
            migration_name,
            checksum,
            timestamp,
        ),
    )
    migration_id = strict_non_negative_int(
        migration_cursor.lastrowid,
        field="schema_migrations.migration_id",
    )
    if (current_version, to_version) == (19, 20):
        if migration_sql != CHANNEL_VALUES_MIGRATION_SQL:
            raise ValueError("schema migration 19→20 必须使用登记的状态版本 SQL")
        validate_legacy_channel_values(connection)
    if (current_version, to_version) == (20, 21) and migration_sql != MESSAGES_VERSION_MIGRATION_SQL:
        raise ValueError("schema migration 20→21 必须使用登记的消息版本 SQL")
    if (current_version, to_version) == (21, 22) and migration_sql != ASSEMBLY_CONTENT_SCHEMA_SQL:
        raise ValueError("schema migration 21→22 必须使用登记的assembly内容SQL")
    if (current_version, to_version) == (22, 23) and migration_sql != VIEW_MEMBERSHIP_MIGRATION_SQL:
        raise ValueError("schema migration 22→23 必须使用登记的view成员SQL")
    if (current_version, to_version) == (23, 24) and migration_sql != EXECUTION_QUEUE_SCHEMA_SQL:
        raise ValueError("schema migration 23→24 必须使用登记的执行队列 SQL")
    if (current_version, to_version) == (24, 25) and migration_sql != SKILL_SELECTION_MIGRATION_SQL:
        raise ValueError("schema migration 24→25 必须使用登记的 Skill 选择 SQL")
    if (current_version, to_version) == (25, 26) and migration_sql != VIEW_CREATION_MIGRATION_SQL:
        raise ValueError("schema migration 25→26 必须使用登记的 view 创建顺序 SQL")
    if (current_version, to_version) == (26, 27):
        if migration_sql != EXECUTION_SCHEDULING_MIGRATION_SQL:
            raise ValueError("schema migration 26→27 必须使用登记的执行调度 SQL")
        if connection.execute("SELECT 1 FROM execution_queue WHERE phase<>'terminal' LIMIT 1").fetchone():
            raise RuntimeError("升级前须在原运行时排空执行队列，不能重解释已冻结的输入上下文")
    if (current_version, to_version) == (27, 28) and migration_sql != TEAM_OBSERVATIONS_MIGRATION_SQL:
        raise ValueError("schema migration 27→28 必须使用登记的团队投递回执 SQL")
    if (current_version, to_version) == (28, 29) and migration_sql != EXECUTION_PAUSE_SCHEMA_SQL:
        raise ValueError("schema migration 28→29 必须使用登记的 Thread 暂停 SQL")
    if (current_version, to_version) == (29, 30) and (
        migration_sql != RESPONSE_OUTLINE_MIGRATION_SQL
    ):
        raise ValueError("schema migration 29→30 必须使用登记的v30轮廓 SQL")
    upgrades_rewind_headers = (current_version, to_version) == (37, 38)
    adds_turnless_execution_index = (current_version, to_version) == (38, 39)
    if upgrades_rewind_headers and migration_sql != CHECKPOINT_REWIND_SCHEMA_SQL:
        raise ValueError("schema migration 37→38 必须使用登记的 Replay header 定位 SQL")
    if adds_turnless_execution_index and migration_sql != storage_version.TURNLESS_EXECUTION_INDEX_SQL:
        raise ValueError("schema migration 38→39 必须使用登记的无 Turn Item 执行索引 SQL")
    execute_atomic_schema_sql(connection, migration_sql)
    if upgrades_rewind_headers:
        execute_atomic_schema_sql(connection, storage_version.CONTEXT_CONTRIBUTIONS_SOURCE_REF_INDEX_SQL)
        ensure_query_indexes(connection)
        ensure_fork_indexes(connection)
        rebuild_checkpoint_rewind_indexes(connection, members="context_membership_items", shared_members=False)
    if (current_version, to_version) == (29, 30):
        migrate_response_outlines(connection, jsonl_path)
        execute_atomic_schema_sql(connection, load_sql(__package__, "migrations/checkpoint/message_projections_029_030_finish.sql"))
    if (current_version, to_version) == (27, 28):
        migrate_team_source_observations(connection)
    if (current_version, to_version) == (21, 22):
        migrate_assembly_content(connection)
    if (current_version, to_version) == (22, 23):
        migrate_members(connection)
        execute_atomic_schema_sql(connection, load_sql(__package__, "migrations/views/view_membership_022_023_finish.sql"))
    meta_result = connection.execute(
        "UPDATE database_meta SET schema_version = ?, updated_at = ? "
        "WHERE singleton_id = 1",
        (to_version, timestamp),
    )
    if meta_result.rowcount != 1:
        raise RuntimeError("SQLite migration database_meta 更新失败")
    migration_result = connection.execute(
        "UPDATE schema_migrations SET status = 'completed', completed_at = ? WHERE migration_id = ?",
        (timestamp, migration_id),
    )
    if migration_result.rowcount != 1:
        raise RuntimeError("SQLite migration journal 更新失败")
    payload = {"from_version": current_version, "to_version": to_version}
    if to_version < 69:
        # 旧候选的连续迁移仍使用原 schema 的事件前像；当前 writer 不消费旧 hash 链。
        previous = connection.execute(
            "SELECT event_hash FROM control_events ORDER BY control_sequence DESC LIMIT 1",
        ).fetchone()
        previous_hash = previous[0] if previous is not None else ""
        event_hash = _hash_bytes(canonical_json_text({
            "kind": "schema_migration", "entity": migration_name,
            "payload": payload, "previous": previous_hash,
        }).encode())
        control_sequence = connection.execute(
            "INSERT INTO control_events(control_id,control_kind,entity_type,entity_id,payload_json,"
            "transaction_id,previous_event_hash,event_hash,created_at) "
            "VALUES (?,'schema_migration','schema',?,?,?,?,?,?)",
            (create_uuid_hex(), migration_name, canonical_json_text(payload),
             transaction_id, previous_hash or None, event_hash, timestamp),
        ).lastrowid
    else:
        control_sequence = RolloutTransactionProjectionMixin._insert_control(
            connection, "schema_migration", "schema", migration_name, None, None, None,
            payload, transaction_id, timestamp,
        )
    control_result = connection.execute(
        "UPDATE database_meta SET last_control_sequence = ?, updated_at = ? WHERE singleton_id = 1",
        (control_sequence, timestamp),
    )
    if control_result.rowcount != 1:
        raise RuntimeError("SQLite migration control sequence 更新失败")
    RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=to_version)
    RolloutSchemaIntrospectionMixin._validate_commit_offsets(
        connection, jsonl_path, validate_jsonl_items=not (upgrades_rewind_headers or adds_turnless_execution_index),
    )


class RolloutMaintenanceOwner(
    RolloutSchemaIntrospectionMixin,
    RolloutOfflineRestoreMixin,
    RolloutIndexMixin,
):
    """备份/恢复/schema 迁移/维护/启动 owner；只通过 host 的锁与连接薄壳工作。"""

    def __init__(self, host: RolloutStorage) -> None:
        self._host = host

    # owner 只转发到唯一 host，不复制第二套连接、锁或提交路径。
    def _lock(
        self,
        thread_id: str,
        checkpoint_ns: str,
        *,
        session_id: str,
    ) -> _RolloutOperationLock:
        return self._host._lock(thread_id, checkpoint_ns, session_id=session_id)

    def _connect(
        self,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        session_id: str,
        read_only: bool = False,
    ) -> sqlite3.Connection:
        return self._host._connect(
            thread_id, checkpoint_ns, session_id=session_id, read_only=read_only
        )

    def _require_current_rollout_format(self, connection: sqlite3.Connection) -> None:
        self._host._require_current_rollout_format(connection)

    def migrate_schema(
        self,
        thread_id: str,
        *,
        session_id: str,
        to_version: int,
        migration_name: str,
        migration_sql: str,
        checkpoint_ns: str = "",
    ) -> None:
        """执行一个事务性的 SQLite schema migration。"""
        thread_id = strict_text(thread_id, field="thread_id")
        checkpoint_ns = strict_text(
            checkpoint_ns, field="checkpoint_ns", allow_empty=True
        )
        to_version = strict_non_negative_int(to_version, field="to_version")
        migration_name = strict_text(migration_name, field="migration_name")
        migration_sql = strict_text(migration_sql, field="migration_sql")
        if to_version < 1:
            raise ValueError("SQLite schema version 必须从 1 开始")
        with self._host._lock(
            thread_id, checkpoint_ns, session_id=session_id
        ):
            self._migrate_schema_locked(
                thread_id, session_id=session_id,
                checkpoint_ns=checkpoint_ns, to_version=to_version,
                migration_name=migration_name, migration_sql=migration_sql,
            )

    def _migrate_schema_locked(
        self, thread_id: str, *, session_id: str,
        checkpoint_ns: str, to_version: int,
        migration_name: str, migration_sql: str,
    ) -> None:
        """调用方持有 owner 写锁；不能在锁内获取独立读 snapshot。"""
        checksum = _hash_bytes(migration_sql.encode("utf-8"))
        with self._host._lock(
            thread_id, checkpoint_ns, session_id=session_id
        ):
            with self._host._connect(
                thread_id,
                checkpoint_ns,
                session_id=session_id,
                read_only=True,
            ) as source:
                self._host._require_rollout_readable(source)
                row = source.execute(
                    "SELECT schema_version, message_format_version, session_id, thread_id "
                    "FROM database_meta WHERE singleton_id = 1"
                ).fetchone()
                if row is None or row[2:] != (session_id, thread_id):
                    raise RuntimeError("schema-incompatible: migration source owner 不一致")
                current_version = strict_non_negative_int(
                    row[0], field="database_meta.schema_version"
                )
                if to_version != current_version + 1:
                    raise ValueError(
                        "SQLite migration 必须按版本顺序执行: "
                        f"current={current_version}, target={to_version}"
                    )
                if (to_version > storage_version.ROLLOUT_SCHEMA_VERSION
                        or (to_version != storage_version.ROLLOUT_SCHEMA_VERSION
                            and (current_version, to_version) not in {(18, 19), (19, 20), (20, 21), (21, 22), (22, 23), (23, 24), (24, 25), (25, 26), (26, 27), (27, 28), (28, 29), (29, 30)})):
                    raise RuntimeError(
                        "当前程序尚未声明目标 SQLite schema 版本: "
                        f"target={to_version}, supported={storage_version.ROLLOUT_SCHEMA_VERSION}"
                    )
                if row[1] != storage_version.MESSAGE_FORMAT_VERSION:
                    raise RuntimeError("schema-incompatible: migration source message format 不一致")
                validate_schema_journal(source, current_version)
                self._host._validate_commit_offsets(
                    source,
                    self._host.jsonl_path(
                        session_id, checkpoint_ns, thread_id=thread_id
                    ),
                )
            backup_path = self._host.root(
                session_id, checkpoint_ns, thread_id=thread_id
            ) / (
                f"index.sqlite.migration-{uuid4().hex}.backup"
            )
            self._backup_index_unlocked(
                thread_id,
                checkpoint_ns,
                session_id=session_id,
                destination=backup_path,
            )
            transaction_id = create_uuid_hex()
            timestamp = _now()
            try:
                with self._host._connect(
                    thread_id, checkpoint_ns, session_id=session_id
                ) as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    migrate_schema_snapshot(
                        connection, current_version=current_version, to_version=to_version,
                        migration_name=migration_name, migration_sql=migration_sql,
                        jsonl_path=self._host.jsonl_path(session_id, checkpoint_ns, thread_id=thread_id),
                        transaction_id=transaction_id, timestamp=timestamp,
                    )
                    connection.commit()
            except BaseException as error:
                self._restore_index_backup_unlocked(
                    thread_id,
                    checkpoint_ns,
                    backup_path,
                    session_id=session_id,
                )
                with self._host._connect(
                    thread_id, checkpoint_ns, session_id=session_id
                ) as connection:
                    failure_time = _now()
                    connection.execute(
                        "INSERT INTO schema_migrations(from_version, to_version, migration_name, migration_checksum, status, started_at, completed_at, error_message) VALUES (?, ?, ?, ?, 'failed', ?, ?, ?)",
                        (
                            current_version,
                            to_version,
                            migration_name,
                            checksum,
                            timestamp,
                            failure_time,
                            failure_detail(
                                error,
                                stage=f"rollout-schema-migration:{current_version}:{to_version}",
                                label="SQLite 迁移失败",
                            ),
                        ),
                    )
                    connection.execute(
                        "UPDATE database_meta SET database_state = 'recovery_required', updated_at = ? WHERE singleton_id = 1",
                        (failure_time,),
                    )
                    connection.commit()
                raise

    def initialize(
        self,
        session_id: str,
        checkpoint_ns: str = "",
        *,
        thread_id: str | None = None,
        validate_jsonl_items: bool = False,
    ) -> RolloutManifest:
        session_id = strict_text(session_id, field="session_id")
        thread_id = self._host.fork_paths.thread_identity(session_id, thread_id)
        checkpoint_ns = strict_text(
            checkpoint_ns, field="checkpoint_ns", allow_empty=True
        )
        with (
            self._host._lock(thread_id, checkpoint_ns, session_id=session_id),
            self._host._path_resolver.thread_resolution_scope(),
        ):
            root = self._host.root(
                session_id, checkpoint_ns, thread_id=thread_id
            )
            with _storage_io(root, "rollout 布局校验失败", "layout_validation", artifact="rollout_layout"):
                root.mkdir(parents=True, exist_ok=True)
                if self._is_removed_rollout_layout(root):
                    raise _storage_failure(root, RuntimeError("rollout 使用了已移除的旧布局"), "layout_validation", artifact="rollout_layout")
            # 只接受当前格式；旧数据在写入前明确拒绝，保留原件。
            existing_index = root / "index.sqlite"
            needs_schema = True
            if existing_index.is_file() and existing_index.stat().st_size > 0:
                with self._existing_index_connection(
                    thread_id,
                    checkpoint_ns,
                    session_id=session_id,
                ) as existing_connection:
                    database_tables = {
                        str(row[0])
                        for row in existing_connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    meta_columns = {
                        str(row[1])
                        for row in existing_connection.execute("PRAGMA table_info(database_meta)")
                    }
                    if "database_meta" in database_tables and existing_connection.execute(
                        "SELECT 1 FROM database_meta LIMIT 1"
                    ).fetchone() is not None:
                        self._validate_schema_state(existing_connection)
                    if "database_meta" in database_tables:
                        execution_columns = {
                            str(row[1])
                            for row in existing_connection.execute(
                                "PRAGMA table_info(executions)"
                            )
                        }
                        if not {"session_id", "thread_id"}.issubset(meta_columns) or not {
                            "session_id", "thread_id"
                        }.issubset(execution_columns):
                            raise RuntimeError(
                                "schema-incompatible: 检测到旧的 Session 级 rollout SQLite。"
                                "该开发期数据不提供自动迁移；请备份后删除这个 SessionThread 的 rollout/"
                                "目录，再让应用按真实 catalog thread_id 重建。"
                            )
                        owner_tables = (
                            "context_assemblies",
                            "context_plans",
                            "context_plan_seal_failures",
                            "context_plan_details",
                        )
                        for table in owner_tables:
                            if table not in database_tables:
                                raise RuntimeError(
                                    "schema-incompatible: rollout 缺少 thread owner 表: "
                                    f"{table}"
                                )
                            columns = {
                                str(row[1])
                                for row in existing_connection.execute(
                                    f"PRAGMA table_info({table})"
                                )
                            }
                            if "thread_id" not in columns:
                                raise RuntimeError(
                                    "schema-incompatible: rollout 表缺少 thread_id: "
                                    f"{table}。该开发期 SQLite 不自动迁移，请备份后删除对应 rollout/ 并重建。"
                                )
                    if "rollout_format_version" not in meta_columns:
                        raise FormatDispatchError(
                            "unsupported_legacy_rollout: 缺少 rollout_format_version；原件保留"
                        )
                    format_row = existing_connection.execute(
                        "SELECT rollout_format_version FROM database_meta WHERE singleton_id = 1"
                    ).fetchone()
                    if format_row is None:
                        # 空结构可继续初始化；已有业务行却缺少 meta 时必须拒绝。
                        business_rows = sum(
                            strict_non_negative_int(
                                existing_connection.execute(
                                    f"SELECT COUNT(*) FROM {table}"
                                ).fetchone()[0],
                                field=f"{table}.count",
                            )
                            for table in (
                                "messages",
                                "item_catalog",
                                "storage_commits",
                                "turn_records",
                                "context_views",
                                "checkpoints",
                                "context_plans",
                                "context_plan_seal_failures",
                            )
                        )
                        if business_rows:
                            raise RuntimeError(
                                "rollout database_meta 缺失但已有业务数据，"
                                "拒绝猜测半成品恢复: recovery_required；原件保留"
                            )
                        # 空结构继续走下面的 meta 初始化。
                    else:
                        needs_schema = False
                        require_current_rollout_format(
                            strict_non_negative_int(
                                format_row[0],
                                field="database_meta.rollout_format_version",
                            )
                        )
            path = root / "rollout.jsonl"
            # 显式初始化与恢复也不能重复 touch 已有文件，避免改变 mtime
            # 并触发无意义的工作区资源刷新；首次创建时才建立 canonical 文件。
            with _storage_io(path, "rollout JSONL 初始化失败", "jsonl_initialization", artifact="rollout_jsonl"):
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    raise _storage_failure(path, RuntimeError("rollout.jsonl 不是安全普通文件"), "jsonl_initialization", artifact="rollout_jsonl")
                if not path.exists():
                    path.touch()
            with self._host._connect(
                thread_id, checkpoint_ns, session_id=session_id
            ) as connection:
                # 既有结构已经在持锁的只读预检中校验；本次仅新建 schema 时再校验。
                # 发布状态和提交链仍每次检查，正文只复用精确字节的校验回执。
                if needs_schema:
                    initialize_rollout_schema(connection, initialize_activation=self._host._initialize_activation)
                self._host._validate_reasoning_projection_connection(connection)
                meta = connection.execute(
                    "SELECT database_state FROM database_meta WHERE singleton_id = 1"
                ).fetchone()
                if meta is not None and meta[0] == "migrating":
                    raise RuntimeError(
                        "rollout-publication-incomplete: target 尚未原子发布；"
                        "保留原始 JSONL/SQLite，必须由对应的发布流程恢复"
                    )
                if meta is None:
                    rollout_id = self._host._rollout_id(
                        session_id, thread_id=thread_id, checkpoint_ns=checkpoint_ns
                    )
                    timestamp = _now()
                    meta_result = connection.execute(
                        """INSERT INTO database_meta(singleton_id, rollout_id, session_id, thread_id,
                            schema_version, message_format_version, database_state,
                            last_message_sequence, last_control_sequence, committed_jsonl_offset,
                            projection_epoch, created_at, updated_at, rollout_format_version)
                            VALUES (1, ?, ?, ?, ?, ?, 'active', 0, 0, 0, 1, ?, ?, ?)""",
                        (
                            rollout_id,
                            session_id,
                            thread_id,
                            storage_version.ROLLOUT_SCHEMA_VERSION,
                            storage_version.MESSAGE_FORMAT_VERSION,
                            timestamp,
                            timestamp,
                            storage_version.ROLLOUT_FORMAT_VERSION,
                        ),
                    )
                    if meta_result.rowcount != 1:
                        raise RuntimeError("rollout database_meta 创建失败")
                    branch_result = connection.execute(
                        "INSERT INTO branches(branch_id, branch_kind, status, head_view_id, head_checkpoint_id, created_at, updated_at) VALUES (?, 'root', 'active', NULL, NULL, ?, ?)",
                        ("branch-001", timestamp, timestamp),
                    )
                    if branch_result.rowcount != 1:
                        raise RuntimeError("rollout root branch 创建失败")
                    branch_meta_result = connection.execute(
                        "UPDATE database_meta SET active_branch_id = 'branch-001' WHERE singleton_id = 1"
                    )
                    if branch_meta_result.rowcount != 1:
                        raise RuntimeError("rollout active branch 写入失败")
                    migration_result = connection.execute(
                        "INSERT INTO schema_migrations(from_version, to_version, migration_name, migration_checksum, status, started_at, completed_at) VALUES (0, ?, ?, ?, 'completed', ?, ?)",
                        (
                            storage_version.ROLLOUT_SCHEMA_VERSION,
                            f"rollout_sqlite_v{storage_version.ROLLOUT_SCHEMA_VERSION}",
                            _hash_bytes(f"rollout_sqlite_v{storage_version.ROLLOUT_SCHEMA_VERSION}".encode()),
                            timestamp,
                            timestamp,
                        ),
                    )
                    if migration_result.rowcount != 1:
                        raise RuntimeError("rollout schema migration journal 创建失败")
                self._ensure_namespace_state(connection, checkpoint_ns, _now())
                database_owner = connection.execute(
                    "SELECT session_id, thread_id FROM database_meta WHERE singleton_id = 1"
                ).fetchone()
                expected_owner = (session_id, thread_id)
                if database_owner != expected_owner:
                    raise RuntimeError(
                        "thread_owner_rollout_mismatch: database_meta owner 与实际 rollout 路径不一致; "
                        f"expected={expected_owner!r}, actual={database_owner!r}"
                    )
                if needs_schema:
                    self._validate_schema_state(connection)
                if (
                    session_id,
                    thread_id,
                    checkpoint_ns,
                ) not in self._host._active_fork_materializations:
                    self._host._recover_fork_materialization(
                        session_id,
                        thread_id,
                        checkpoint_ns,
                        connection,
                        path,
                    )
                committed_offset_row = connection.execute(
                    "SELECT committed_jsonl_offset FROM database_meta WHERE singleton_id = 1"
                ).fetchone()
                if committed_offset_row is None:
                    raise RuntimeError("rollout database_meta committed offset 缺失")
                committed_offset = strict_non_negative_int(
                    committed_offset_row[0],
                    field="database_meta.committed_jsonl_offset",
                )
                with _storage_io(path, "rollout JSONL 已提交偏移检查失败", "committed_offset_validation", artifact="rollout_jsonl"):
                    file_size = path.stat().st_size
                if file_size < committed_offset:
                    result = connection.execute(
                        "UPDATE database_meta SET database_state = 'recovery_required', updated_at = ? WHERE singleton_id = 1",
                        (_now(),),
                    )
                    if result.rowcount != 1:
                        raise RuntimeError("rollout recovery_required 状态写入失败")
                    raise TypeError(
                        "rollout.jsonl 小于 SQLite 已提交偏移，无法安全恢复"
                    )
                # 先验证 meta、提交链及 catalog 的同一边界；损坏的 meta
                # 不能成为截断依据，否则会在报错前删除已提交 item。
                self._host._validate_commit_offsets(
                    connection,
                    path,
                    validate_jsonl_items=validate_jsonl_items,
                )
                if file_size > committed_offset:
                    reconcile_jsonl_tail(path, committed_offset)
                manifest = self._manifest_from_connection(connection, checkpoint_ns)
                # 性能索引不改变事实格式；既有库通过初始化校验后补建，普通只读不写库。
                # 非唯一索引只加速定位，重复坐标继续由原读取校验明确报告。
                if not needs_schema:
                    # 索引替换与其他补建共用事务，失败不能只删掉旧索引。
                    if not connection.in_transaction:
                        connection.execute("BEGIN IMMEDIATE")
                    ensure_query_indexes(connection)
                return manifest
