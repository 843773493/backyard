"""固定旧来源的会话历史升级；复用原维护屏障、备份、CAS 发布与恢复。"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

from app.core.config_migration_guard import (
    ROLLOUT_V84_MIGRATION_JOURNAL,
    ROLLOUT_V85_MIGRATION_JOURNAL,
    ROLLOUT_V86_MIGRATION_JOURNAL,
    ROLLOUT_V91_MIGRATION_JOURNAL,
    config_migration_marker,
    require_settled_config_migration,
)
from app.core.config_migration_guard import (
    ROLLOUT_V92_MIGRATION_JOURNAL as ROLLOUT_STORAGE_JOURNAL,
)
from app.core.filesystem import fsync_directory, rename_entry_exclusive
from app.core.identifier import validate_thread_id
from app.core.session_catalog_store import SessionCatalogStore
from app.core.session_catalog_store.migrations.v11_sqlite_to_v12_sqlite import (
    # backyard.migrations:session.catalog.sqlite:11:12
    # backyard.plan:session-history
    # backyard.source:_SESSION_HISTORY_SOURCE
    upgrade_catalog_v11,
    validate_catalog_v11,
)
from app.core.session_catalog_store.migrations.v13_sqlite_to_v14_sqlite import (
    # backyard.migrations:session.catalog.sqlite:13:14
    # backyard.plan:session-thread-selection
    upgrade_catalog_v13,
)
from app.core.session_catalog_store.migrations.v14_sqlite_to_v15_sqlite import (
    # backyard.migrations:session.catalog.sqlite:14:15
    # backyard.plan:session-archive
    # backyard.source:_SESSION_ARCHIVE_SOURCE
    upgrade_catalog_v14,
)
from app.core.session_catalog_store.migrations.v15_sqlite_to_v17_sqlite import (
    # backyard.migrations:session.catalog.sqlite:15:17
    # backyard.plan:workspace-copy
    # backyard.source:_WORKSPACE_COPY_SOURCE
    upgrade_catalog_v15,
)
from app.core.session_catalog_store.migrations.v17_sqlite_to_v18_sqlite import (
    # backyard.migrations:session.catalog.sqlite:17:18
    # backyard.plan:session-sibling-order
    # backyard.source:_INSIDERS_140_CATALOG_SOURCE
    # backyard.source:_INSIDERS_141_CATALOG_SOURCE
    upgrade_catalog_v17,
)
from app.core.session_catalog_store.schema_validation import require_catalog_schema
from app.core.session_catalog_store.subtree_delete import (
    read_completed_subtree_deletes,
    read_pending_subtree_deletes,
)
from app.core.session_catalog_store.validators import validate_session_storage_identity
from app.core.session_control_communication_ledger.reads import (
    unsettled_legacy_communication,
)
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.migrations.v18_sqlite_to_v20_sqlite import (
    # backyard.migrations:session.control.sqlite:18:20
    # backyard.plan:session-history
    # backyard.source:_SESSION_HISTORY_SOURCE
    upgrade_control_v18,
    validate_control_v18,
)
from app.core.session_control_store.migrations.v20_sqlite_to_v21_sqlite import (
    # backyard.migrations:session.control.sqlite:20:21
    # backyard.plan:session-queue-dispatch
    # backyard.source:_QUEUE_DISPATCH_SOURCE
    upgrade_control_v20,
    validate_control_v20,
)
from app.core.session_control_store.migrations.v22_sqlite_to_v23_sqlite import (
    # backyard.migrations:session.control.sqlite:22:23
    # backyard.plan:session-thread-selection
    upgrade_control_v22,
)
from app.core.session_control_store.migrations.v23_sqlite_to_v24_sqlite import (
    # backyard.migrations:session.control.sqlite:23:24
    # backyard.plan:session-task-turns
    # backyard.source:_TASK_TURNS_SOURCE
    upgrade_control_v23,
)
from app.core.session_control_store.migrations.v24_sqlite_to_v25_sqlite import (
    # backyard.migrations:session.control.sqlite:24:25
    # backyard.plan:session-archive
    # backyard.source:_SESSION_ARCHIVE_SOURCE
    upgrade_control_v24,
)
from app.core.session_control_store.migrations.v25_sqlite_to_v26_sqlite import (
    # backyard.migrations:session.control.sqlite:25:26
    # backyard.plan:thread-collaboration
    # backyard.source:_THREAD_COLLABORATION_SOURCE
    upgrade_control_v25,
)
from app.core.session_control_store.migrations.v26_sqlite_to_v27_sqlite import (
    # backyard.migrations:session.control.sqlite:26:27
    # backyard.plan:workspace-copy
    # backyard.source:_WORKSPACE_COPY_SOURCE
    upgrade_control_v26,
)

# backyard.migrations:session.control.sqlite:27:28
# backyard.plan:session-naming
# backyard.source:_SESSION_NAMING_SOURCE
from app.core.session_control_store.migrations.v28_sqlite_to_v29_sqlite import (
    # backyard.migrations:session.control.sqlite:28:29
    # backyard.plan:thread-reasoning-effort
    # backyard.source:_THREAD_REASONING_EFFORT_SOURCE
    upgrade_control_to_v29,
)
from app.core.session_control_store.migrations.v29_sqlite_to_v33_sqlite import (
    UnmappedControlHistoryError,
    require_control_upgrade_source,
    # backyard.migrations:session.control.sqlite:29:33
    # backyard.plan:thread-deletion
    # backyard.source:_THREAD_DELETION_SOURCE
    upgrade_control_v29_to_v33,
)
from app.core.session_control_store.migrations.v30_sqlite_to_v33_sqlite import (
    require_v30_delete_receipt_targets,
    # backyard.migrations:session.control.sqlite:30:33
    # backyard.plan:thread-deletion
    # backyard.source:_PRECISE_THREAD_DELETION_SOURCE
    upgrade_control_v30_to_v33,
)
from app.core.session_control_thread_catalog.activity import DirectoryActivity
from app.core.session_control_thread_catalog.migrations.v33_sqlite_to_v34_sqlite import (
    # backyard.migrations:session.control.sqlite:33:34
    # backyard.plan:thread-deletion
    # backyard.source:_INSIDERS_123_CONTROL_SOURCE
    initialize_directory,
    validate_control_v33,
)
from app.core.session_control_thread_catalog.thread_catalog import (
    read_fence_row,
    read_published_child_thread_locator,
)
from app.core.session_subtree_delete import session_delete_isolation_directory
from app.core.sqlite_state import sqlite_file_uri
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.rollout_context.execution.directory import (
    read_directory_activity,
)
from app.services.infrastructure.rollout_context.storage.migrations.fork_indexes import (
    needs_fork_indexes,
    upgrade_fork_indexes,
)
from app.services.infrastructure.rollout_context.storage.migrations.request_budget_index import (
    needs_request_budget_index,
    upgrade_request_budget_index,
)
from app.services.infrastructure.rollout_context.storage.migrations.v3_jsonl_to_v4_jsonl import (
    # backyard.migrations:rollout.canonical-jsonl:3:4
    # backyard.plan:session-task-turns
    # backyard.source:_TASK_TURNS_SOURCE
    convert_canonical_v3,
)
from app.services.infrastructure.rollout_context.storage.migrations.v26_sqlite_to_v28_sqlite import (
    # backyard.migrations:rollout.schema:26:28
    # backyard.plan:session-history
    # backyard.source:_SESSION_HISTORY_SOURCE
    upgrade_rollout_v26,
    validate_rollout_v26,
)
from app.services.infrastructure.rollout_context.storage.migrations.v34_sqlite_to_v35_sqlite import (
    # backyard.migrations:rollout.schema:34:35
    # backyard.plan:session-queue-dispatch
    # backyard.source:_QUEUE_DISPATCH_SOURCE
    upgrade_rollout_v34,
    validate_rollout_v34,
)
from app.services.infrastructure.rollout_context.storage.migrations.v36_sqlite_to_v37_sqlite import (
    # backyard.migrations:rollout.schema:36:37
    # backyard.plan:session-task-turns
    # backyard.source:_TASK_TURNS_SOURCE
    upgrade_rollout_v36,
    validate_rollout_v36,
)
from app.services.infrastructure.rollout_context.storage.migrations.v37_sqlite_to_v38_sqlite import (
    # backyard.migrations:rollout.schema:37:38
    # backyard.plan:session-replay-header-index
    # backyard.source:_REPLAY_HEADER_INDEX_SOURCE
    needs_checkpoint_rewind_index,
    upgrade_rollout_v37,
)
from app.services.infrastructure.rollout_context.storage.migrations.v38_sqlite_to_v39_sqlite import (
    needs_turnless_execution_index,
    # backyard.migrations:rollout.schema:38:39
    # backyard.plan:session-turnless-execution-index
    # backyard.source:_TURNLESS_EXECUTION_INDEX_SOURCE
    upgrade_rollout_v38,
)
from app.services.infrastructure.rollout_context.storage.migrations.v40_sqlite_to_v41_sqlite import (
    # backyard.migrations:rollout.schema:40:41
    # backyard.plan:session-naming
    # backyard.source:_SESSION_NAMING_SOURCE
    upgrade_rollout_v40,
    validate_rollout_v40,
)
from app.services.infrastructure.rollout_context.storage.migrations.v41_sqlite_to_v42_sqlite import (
    # backyard.migrations:rollout.schema:41:42
    # backyard.plan:thread-notices
    # backyard.source:_THREAD_NOTICES_SOURCE
    upgrade_rollout_v41,
)
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v86_sqlite import (
    ROLLOUT_STORAGE_UPGRADES,
)
from app.services.infrastructure.rollout_context.storage.migrations.v84_sqlite_to_v85_sqlite import (
    require_settled_legacy_thread_inputs,
)
from app.services.infrastructure.rollout_context.storage.migrations.v86_sqlite_to_v87_sqlite import (
    validate_rollout_v86,
)
from app.services.infrastructure.rollout_context.storage.migrations.v86_sqlite_to_v92_sqlite import (
    # backyard.migrations:rollout.schema:86:92
    # backyard.plan:rollout-storage
    # backyard.source:_INSIDERS_123_CONTROL_SOURCE
    finish_rollout_upgrade,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_SCHEMA_VERSION,
    rollout_index_body_version,
)
from app.services.infrastructure.session_trace.migrations.v1_jsonl_to_v3_sqlite import (
    LEGACY_FILES,
    # backyard.migrations:trace.sqlite:1:3
    # backyard.plan:session-history
    # backyard.source:_SESSION_HISTORY_SOURCE
    # backyard.artifact:jsonl-to-sqlite
    convert_trace_v1,
    iter_v1_trace,
)
from app.services.infrastructure.session_trace.trace_database import (
    upgrade_trace_schema,
)
from configs.installer import atomic_write
from configs.maintenance.runtime_logging_commit import (
    MigrationAsset,
    MigrationJournal,
    _digest,
    _directory_digest,
    _json_bytes,
    _lock_databases,
    _publish,
    require_migration_directory_readable,
)

_SESSION_HISTORY_SOURCE = "bf0f2e1d9d037efcb0210c458fa157fb4d54a27a"
_QUEUE_DISPATCH_SOURCE = "cecd06d38778a28d7ec0de4eef66a3446fa2eb17"
_TASK_TURNS_SOURCE = "7e9a1c3efbb8fdee7c0da238e353a52a42f303cf"
_SESSION_ARCHIVE_SOURCE = "e63b4f1d6ff02400c286112d99353bcab1dc9ccb"
SESSION_ARCHIVE_JOURNAL = ".session-archive-migration.json"
_THREAD_COLLABORATION_SOURCE = "fd00594435e90fd7292dcc029477036c2122d88a"
THREAD_COLLABORATION_JOURNAL = ".thread-collaboration-migration.json"
_WORKSPACE_COPY_SOURCE = "239d376789ad8573a7cc37a182d67f5fa01103eb"
WORKSPACE_COPY_JOURNAL = ".workspace-copy-history-migration.json"
# TODO(1.0.40／1.0.41 Insiders): 原 v17 来源退出支持后再收口独立升级入口。
_INSIDERS_140_CATALOG_SOURCE = "76441755d878cd8825fcf8b1bd622094b2563510"
_INSIDERS_141_CATALOG_SOURCE = "2bd121708036fca3376078588fadfd42a1f77a89"
SESSION_SIBLING_ORDER_JOURNAL = ".session-sibling-order-migration.json"
_FORK_INDEX_SOURCE = "9e6aad330dda223fed2fc3e678ea9b1b0deb234f"
FORK_INDEX_JOURNAL = ".session-fork-index-migration.json"
_REQUEST_BUDGET_INDEX_SOURCE = "6c76bab3d14c9d579ccbbc6af9fda3ca4e03f5b4"
REQUEST_BUDGET_INDEX_JOURNAL = ".session-request-budget-index-migration.json"
_REPLAY_HEADER_INDEX_SOURCE = "a878cacd7ff092c4af182f7b81b9ec6673cfe23b"
REPLAY_HEADER_INDEX_JOURNAL = ".session-replay-header-index-migration.json"
_TURNLESS_EXECUTION_INDEX_SOURCE = "461d43d9fa2a2cd50308e84c1afc04d203e98faf"
TURNLESS_EXECUTION_INDEX_JOURNAL = ".session-turnless-execution-index-migration.json"

_SESSION_NAMING_SOURCE = "3626846bf8caa858521ef31a11377c2ac6985169"
_THREAD_NOTICES_SOURCE = "8736e8ac971c08435132fe277ed5b8fd553a00f3"
THREAD_NOTICES_JOURNAL = ".thread-notices-history-migration.json"
LEGACY_ROLLOUT_MANIFESTS_JOURNAL = ".rollout-manifests-history-migration.json"
LEGACY_ROLLOUT_STORAGE_JOURNAL = ".rollout-storage-migration.json"
SESSION_NAMING_JOURNAL = ".session-naming-history-migration.json"
_THREAD_REASONING_EFFORT_SOURCE = "9f4d0f0d3a2b4c5d6e7f8091a2b3c4d5e6f70819"
THREAD_REASONING_EFFORT_JOURNAL = ".session-thread-reasoning-effort-migration.json"
_THREAD_DELETION_SOURCE = "20b8a459125d71f836cf74f7844ef8ce8176f08a"
_PRECISE_THREAD_DELETION_SOURCE = "1fc779962ab5c42223cb4572e068a35924602632"
# TODO(1.0.23-insiders): 该来源退出支持后收口独立 v33 输入和旧回执恢复。
_INSIDERS_123_CONTROL_SOURCE = "d35ea6a012424ce71014b0a1d14e5f67af5f8fe0"
_THREAD_DELETION_UPGRADES = {29: upgrade_control_v29_to_v33, 30: upgrade_control_v30_to_v33}
_DIRECTORY_UPGRADE_SOURCES = {*_THREAD_DELETION_UPGRADES, 33}
LEGACY_THREAD_DELETION_JOURNAL = ".session-thread-deletion-migration.json"
LEGACY_PENDING_DELETE_CONTROL_JOURNAL = ".session-pending-delete-control-migration.json"
V33_THREAD_DELETION_JOURNAL = ".session-thread-deletion-v33-migration.json"
V33_PENDING_DELETE_CONTROL_JOURNAL = ".session-pending-delete-control-v33-migration.json"
THREAD_DELETION_JOURNAL = ".session-thread-deletion-v34-migration.json"
PENDING_DELETE_CONTROL_JOURNAL = ".session-pending-delete-control-v34-migration.json"


@dataclass(frozen=True)
class SessionHistoryPlan:
    workspace: Path
    databases: tuple[tuple[Path, Callable[[sqlite3.Connection], None]], ...]
    traces: tuple[tuple[Path, str, str], ...]
    source_commit: str = _SESSION_HISTORY_SOURCE
    rollouts: tuple[tuple[Path, str, str], ...] = ()


@dataclass(frozen=True)
class RolloutSchemaPreflight:
    notices: SessionHistoryPlan | None
    storage: SessionHistoryPlan | None
    requires_upgrade: bool


class SessionHistoryJournal(MigrationJournal):
    format_version: Literal[1]
    source_commit: str
    discarded_trace_events: list[dict[str, object]]


class UnsupportedHistorySchemaError(ValueError):
    """登记的 Workspace 历史控制库没有到当前版的转换。"""


def _readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("BEGIN")
    return connection


def _checkpoint(path: Path) -> None:
    # 整文件备份及 CAS 必须包含已提交 WAL；忙碌 reader/writer 不能被文件替换绕过。
    with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=rw", uri=True, timeout=0)) as connection:
        if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
            raise RuntimeError(f"历史 SQLite 仍有活跃使用者，保留原件: {path}")


def preview_session_archive(workspace: Path) -> SessionHistoryPlan | None:
    """按会话目录登记定位归档功能上线前的存储组合。"""
    box = workspace / ".bkyd"
    catalog = box / "navigation/session-catalog.sqlite"
    if not catalog.exists():
        return None
    with closing(_readonly(catalog)) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version in {15, 17, SessionCatalogStore.SCHEMA_VERSION}:
            return None
        if version != 14:
            raise UnsupportedHistorySchemaError(
                f"会话目录 catalog v{version} 缺少到当前 catalog v{SessionCatalogStore.SCHEMA_VERSION}、"
                f"control v{SessionControlStore.SCHEMA_VERSION} 的完整升级链，保留原件: {catalog}"
            )
        require_catalog_schema(connection, database_path=catalog, current=14, database_label="迁移来源")
        sessions = connection.execute(
            "SELECT node_id, created_at, storage_relative_locator, workspace_id, main_thread_id "
            "FROM nodes WHERE kind='session' ORDER BY node_id"
        ).fetchall()
    if catalog.resolve() != catalog:
        raise ValueError(f"会话目录路径已被替换，保留原件: {catalog}")
    workspace_id = read_workspace_id(workspace) if sessions else None
    databases: list[tuple[Path, Callable[[sqlite3.Connection], None]]] = []
    for session_id, created_at, locator, owner, main_thread_id in sessions:
        validate_session_storage_identity(session_id, datetime.fromisoformat(created_at), locator)
        control = box / locator / "session-control.sqlite"
        if owner != workspace_id or not control.is_file() or control.resolve() != control:
            raise ValueError(f"会话控制库与登记来源不符，保留原件: {control}")
        with closing(_readonly(control)) as source:
            control_version = source.execute("PRAGMA user_version").fetchone()[0]
            if control_version != 24:
                raise ValueError(f"归档升级要求会话控制库 v24，实际 v{control_version}，保留原件: {control}")
            main = source.execute("SELECT thread_id FROM thread_catalog WHERE kind='main'").fetchall()
            if [row[0] for row in main] != [main_thread_id]:
                raise ValueError(f"控制库与 catalog 主 Thread 不一致，保留原件: {session_id}")
        databases.append((control, upgrade_control_v24))
    # 目录最后发布，当前目录版本代表该工作区的整批控制库已完成转换。
    databases.append((catalog, partial(upgrade_catalog_v14, path=catalog)))
    return SessionHistoryPlan(workspace, tuple(databases), (), _SESSION_ARCHIVE_SOURCE)


def preview_thread_collaboration(workspace: Path) -> SessionHistoryPlan | None:
    """验证有效 catalog 中的原 v25 owner，只规划添加通信字段。"""
    box = workspace / ".bkyd"
    catalog = box / "navigation/session-catalog.sqlite"
    if not catalog.exists():
        return None
    with closing(_readonly(catalog)) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != 15:
            return None  # 前置 catalog 升级仍由原维护阶段执行。
        sessions = connection.execute(
            "SELECT node_id,created_at,storage_relative_locator,main_thread_id FROM nodes WHERE kind='session' ORDER BY node_id",
        ).fetchall()
    databases = []
    for session_id, created_at, locator, main_thread_id in sessions:
        validate_session_storage_identity(session_id, datetime.fromisoformat(created_at), locator)
        control = box / locator / "session-control.sqlite"
        if not control.is_file() or control.resolve() != control:
            raise ValueError(f"控制库与 catalog 登记来源不符，保留原件: {control}")
        with closing(_readonly(control)) as before:
            current = before.execute("PRAGMA user_version").fetchone()[0]
            if current in {26, SessionControlStore.SCHEMA_VERSION}:
                continue
            if current != 25:
                raise UnsupportedHistorySchemaError(f"通信协作升级只接受 v25，实际 v{current}，保留原件: {control}")
            main = before.execute("SELECT thread_id FROM thread_catalog WHERE kind='main'").fetchall()
            if [row[0] for row in main] != [main_thread_id]:
                raise ValueError(f"控制库与 catalog 主 Thread 不一致，保留原件: {session_id}")
        databases.append((control, upgrade_control_v25))
    return SessionHistoryPlan(workspace, tuple(databases), (), _THREAD_COLLABORATION_SOURCE) if databases else None


def _upgrade_catalog_after_archive(connection: sqlite3.Connection, *, path: Path) -> None:
    upgrade_catalog_v15(connection, path=path)
    upgrade_catalog_v17(connection, path=path)


def preview_workspace_copy(workspace: Path) -> SessionHistoryPlan | None:
    """根据 v15 权威目录定位控制库；不扫描磁盘找会话或重建历史。"""
    box = workspace / ".bkyd"
    catalog = box / "navigation/session-catalog.sqlite"
    if not catalog.exists():
        return None
    with closing(_readonly(catalog)) as source:
        version = source.execute("PRAGMA user_version").fetchone()[0]
        if version in {17, SessionCatalogStore.SCHEMA_VERSION}:
            return None
        if version != 15 or catalog.resolve() != catalog:
            raise UnsupportedHistorySchemaError(f"工作区复制升级只接受原会话目录 v15，实际 v{version}: {catalog}")
        require_catalog_schema(source, database_path=catalog, current=15, database_label="工作区复制迁移来源")
        if source.execute("SELECT 1 FROM session_creation_records WHERE state='preparing' LIMIT 1").fetchone():
            raise ValueError(f"会话目录存在尚未发布的本地创建，须由原版本恢复后再升级: {catalog}")
        sessions = source.execute(
            "SELECT node_id, created_at, storage_relative_locator, workspace_id, main_thread_id "
            "FROM nodes WHERE kind='session' ORDER BY node_id",
        ).fetchall()
        workspace_id = read_workspace_id(workspace)
        completed_deletes = read_completed_subtree_deletes(source, workspace_id)
    databases: list[tuple[Path, Callable[[sqlite3.Connection], None]]] = []
    for session_id, created_at, locator, owner, main_thread_id in sessions:
        validate_session_storage_identity(session_id, datetime.fromisoformat(created_at), locator)
        control = box / locator / CONTROL_DATABASE_NAME
        if owner != workspace_id or not control.is_file() or control.resolve() != control:
            raise ValueError(f"控制库与 catalog 登记来源不符，保留原件: {control}")
        with closing(_readonly(control)) as source:
            current = source.execute("PRAGMA user_version").fetchone()[0]
            if current not in {25, 26}:
                raise UnsupportedHistorySchemaError(f"工作区复制升级要求会话控制库 v25 或 v26，实际 v{current}: {control}")
            if [row[0] for row in source.execute("SELECT thread_id FROM thread_catalog WHERE kind='main'")] != [main_thread_id]:
                raise ValueError(f"控制库与 catalog 主 Thread 不一致，保留原件: {session_id}")
        databases.append((control, _upgrade_control_after_archive if current == 25 else upgrade_control_v26))
    for record in completed_deletes:
        for session_id in record.frozen_session_locators:
            directory = session_delete_isolation_directory(box / "sessions", record.subtree_delete_idempotency_key, session_id)
            if not directory.exists() and not directory.is_symlink():
                continue  # 回放窗口结束后原 owner 已回收物理节点。
            control = directory / CONTROL_DATABASE_NAME
            if not control.is_file() or control.resolve() != control:
                raise ValueError(f"隔离控制库与冻结删除记录不符，保留原件: {control}")
            with closing(_readonly(control)) as source:
                if source.execute("PRAGMA user_version").fetchone()[0] != 26:
                    continue  # 早于已支持来源的隔离旧库只保留原件。
                if read_fence_row(source, database_path=control)["state"] != "deleting":
                    raise ValueError(f"隔离控制库的 fence 与冻结删除记录不符，保留原件: {control}")
            databases.append((control, upgrade_control_v26))
    databases.append((catalog, partial(_upgrade_catalog_after_archive, path=catalog)))
    return SessionHistoryPlan(workspace, tuple(databases), (), _WORKSPACE_COPY_SOURCE)


def preview_session_sibling_order(workspace: Path) -> SessionHistoryPlan | None:
    catalog = workspace / ".bkyd/navigation/session-catalog.sqlite"
    if not catalog.exists():
        return None
    with closing(_readonly(catalog)) as source:
        if source.execute("PRAGMA user_version").fetchone()[0] != 17:
            return None
        if catalog.resolve() != catalog:
            raise ValueError(f"会话目录路径已被替换，保留原件: {catalog}")
        require_catalog_schema(source, database_path=catalog, current=17, database_label="迁移来源")
    return SessionHistoryPlan(
        workspace, ((catalog, partial(upgrade_catalog_v17, path=catalog)),), (), _INSIDERS_140_CATALOG_SOURCE,
    )


def _upgrade_control_after_archive(connection: sqlite3.Connection) -> None:
    upgrade_control_v25(connection)
    upgrade_control_v26(connection)


def preview_fork_indexes(workspace: Path) -> SessionHistoryPlan | None:
    return _preview_rollout_indexes(workspace, needs_fork_indexes, upgrade_fork_indexes, _FORK_INDEX_SOURCE)


def preview_request_budget_index(workspace: Path) -> SessionHistoryPlan | None:
    return _preview_rollout_indexes(
        workspace, needs_request_budget_index, upgrade_request_budget_index, _REQUEST_BUDGET_INDEX_SOURCE,
    )


def preview_replay_header_index(workspace: Path) -> SessionHistoryPlan | None:
    return _preview_rollout_indexes(
        workspace, needs_checkpoint_rewind_index, upgrade_rollout_v37, _REPLAY_HEADER_INDEX_SOURCE,
    )


def preview_turnless_execution_index(workspace: Path) -> SessionHistoryPlan | None:
    return _preview_rollout_indexes(
        workspace, needs_turnless_execution_index, upgrade_rollout_v38, _TURNLESS_EXECUTION_INDEX_SOURCE,
    )


def _preview_rollout_indexes(
    workspace: Path, needs_index: Callable[..., bool],
    upgrade: Callable[..., None], source_commit: str,
) -> SessionHistoryPlan | None:
    databases = []
    for session_id, thread_id, path in _registered_rollout_indexes(workspace):
        jsonl = path.with_name("rollout.jsonl")
        with closing(_readonly(path)) as source:
            version = _rollout_index_version(source, path, session_id, thread_id)
            if version in ROLLOUT_STORAGE_UPGRADES or version == ROLLOUT_SCHEMA_VERSION:
                continue
            if needs_index(source, jsonl, session_id=session_id, thread_id=thread_id):
                databases.append((path, partial(
                    upgrade, jsonl=jsonl, session_id=session_id, thread_id=thread_id,
                )))
    return SessionHistoryPlan(workspace, tuple(databases), (), source_commit) if databases else None


def _rollout_index_version(source: sqlite3.Connection, path: Path, session_id: str, thread_id: str) -> int:
    owner = source.execute(
        "SELECT session_id,thread_id,schema_version,rollout_format_version,database_state "
        "FROM database_meta WHERE singleton_id=1",
    ).fetchone()
    if (owner is None or tuple(owner[:2]) != (session_id, thread_id) or owner[4] != "active"
            or owner[3] != rollout_index_body_version(owner[2])):
        raise ValueError(f"rollout 版本或 owner 与登记不符，保留原件: {path}")
    if owner[2] == 86:
        validate_rollout_v86(source, jsonl=path.with_name("rollout.jsonl"))
    return int(owner[2])


def frozen_rollout_body(index: Path, journal_path: Path) -> Path:
    """旧索引仍在用时，只接受原计划中可核验的同一份正文。"""
    journal = json.loads(journal_path.read_bytes())
    body = index.with_name("rollout.jsonl")
    files = [asset for asset in journal["assets"] if asset["kind"] == "file"]
    if journal["state"] not in {"prepared", "applying"} or [Path(asset["path"]) for asset in files] != [body, index]:
        raise RuntimeError(f"Thread Rollout 升级记录与旧索引不符，保留原件: {index}")
    original = Path(files[0]["before"])
    if (_digest(original) != files[0]["before_digest"] or _digest(index) != files[1]["before_digest"]
            or _digest(body) not in (files[0]["before_digest"], files[0]["after_digest"])):
        raise RuntimeError(f"Thread Rollout 升级原件与发布记录不符，保留原件: {index}")
    return original


def validate_frozen_rollout_storage_target(
    journal_path: Path, journal: SessionHistoryJournal | None = None,
) -> None:
    """按原回执核对已冻结的发布目标，结算后再转换到当前结构。"""
    if journal is None:
        journal = cast(SessionHistoryJournal, json.loads(journal_path.read_bytes()))
    if journal["state"] in {"restoring", "restored"}:
        return
    # TODO: 待 v84／v85／v86 冻结计划退出支持范围后移除其冻结计划。
    targets = {
        ROLLOUT_V84_MIGRATION_JOURNAL: {84, 85, 86},
        ROLLOUT_V85_MIGRATION_JOURNAL: {85},
        ROLLOUT_V86_MIGRATION_JOURNAL: {86},
        ROLLOUT_V91_MIGRATION_JOURNAL: {91},
    }.get(journal_path.name, {ROLLOUT_SCHEMA_VERSION})
    files = [asset for asset in journal["assets"] if asset["kind"] == "file"]
    verifies_body = journal_path.name in {ROLLOUT_V91_MIGRATION_JOURNAL, ROLLOUT_STORAGE_JOURNAL}
    body_candidate = None
    for asset in files:
        path = Path(asset["path"])
        if path.name == "rollout.jsonl" and verifies_body and body_candidate is None:
            body_candidate = asset
            continue
        if path.name != "index.sqlite":
            raise UnsupportedHistorySchemaError(f"冻结的 Rollout 索引与正文候选顺序不符，保留原件: {journal_path}")
        with closing(_readonly(Path(asset["after"]))) as candidate:
            version, body_format, committed = candidate.execute(
                "SELECT schema_version,rollout_format_version,committed_jsonl_offset FROM database_meta WHERE singleton_id=1",
            ).fetchone()
            if version not in targets:
                raise UnsupportedHistorySchemaError(
                    f"冻结的 Rollout v{version} 候选与迁移记录的目标版本不一致，"
                    f"保留原件和迁移记录: {journal_path}"
                )
            if verifies_body:
                if body_candidate is not None:
                    matches_body = (
                        Path(body_candidate["path"]) == path.with_name("rollout.jsonl")
                        and Path(body_candidate["after"]).stat().st_size == committed
                    )
                elif journal_path.name == ROLLOUT_STORAGE_JOURNAL:
                    with closing(_readonly(Path(asset["before"]))) as original:
                        matches_body = tuple(original.execute(
                            "SELECT schema_version,rollout_format_version,committed_jsonl_offset FROM database_meta WHERE singleton_id=1",
                        ).fetchone()) == (91, body_format, committed)
                else:
                    matches_body = False
                if body_format != rollout_index_body_version(version) or not matches_body:
                    raise UnsupportedHistorySchemaError(f"冻结的 Rollout 索引与正文候选不匹配，保留原件: {journal_path}")
                body_candidate = None
            if version == 84 and journal["state"] != "completed":
                require_settled_legacy_thread_inputs(candidate, jsonl=Path(asset["path"]).with_name("rollout.jsonl"))
    if verifies_body and (not files or body_candidate is not None):
        raise UnsupportedHistorySchemaError(f"冻结的 Rollout 索引与正文候选不完整，保留原件: {journal_path}")


def preview_session_naming(workspace: Path, *, include_rollouts: bool = True) -> SessionHistoryPlan | None:
    """只转换已交付 0.0.58 的 control v27 和 rollout v40；不接管旧隔离记录。"""
    if not include_rollouts:
        plan = preview_thread_reasoning_effort(workspace)
        return replace(plan, source_commit=_SESSION_NAMING_SOURCE) if plan is not None else None
    databases = []
    for session_id, main, control in _registered_session_controls(workspace):
        with closing(_readonly(control)) as source:
            version = source.execute("PRAGMA user_version").fetchone()[0]
            if version not in {27, 28, *_DIRECTORY_UPGRADE_SOURCES, SessionControlStore.SCHEMA_VERSION}:
                raise UnsupportedHistorySchemaError(f"会话命名升级不支持控制库 v{version}，保留原件: {control}")
            if version in {27, 28}:
                databases.append((control, upgrade_control_to_v29))
            paths = _registered_session_rollouts(source, control, main)
        for thread_id, path in paths:
            jsonl = path.with_name("rollout.jsonl")
            with closing(_readonly(path)) as source:
                version = _rollout_index_version(source, path, session_id, thread_id)
                if version in (41, *ROLLOUT_STORAGE_UPGRADES, ROLLOUT_SCHEMA_VERSION):
                    continue
                if version != 40:
                    raise UnsupportedHistorySchemaError(f"会话命名升级不支持 rollout v{version}，保留原件: {path}")
                validate_rollout_v40(source, jsonl)
                databases.append((path, partial(upgrade_rollout_v40, jsonl=jsonl)))
    return SessionHistoryPlan(workspace, tuple(databases), (), _SESSION_NAMING_SOURCE) if databases else None


def preview_rollout_schema_upgrades(
    workspace: Path, *, check_detail_access: bool = False, startup_preview: bool = False,
) -> RolloutSchemaPreflight:
    notices = []
    storage = []
    requires_upgrade = False
    oldest_storage_version = ROLLOUT_SCHEMA_VERSION
    journal_path = workspace / ".bkyd" / ROLLOUT_STORAGE_JOURNAL
    if journal_path.exists():
        journal = cast(SessionHistoryJournal, json.loads(journal_path.read_bytes()))
        if journal["state"] != "completed":
            validate_frozen_rollout_storage_target(journal_path, journal)
    for session_id, thread_id, path in _registered_rollout_indexes(workspace):
        journal_path = next((entry for name in (ROLLOUT_STORAGE_JOURNAL, ROLLOUT_V91_MIGRATION_JOURNAL, ROLLOUT_V86_MIGRATION_JOURNAL, ROLLOUT_V85_MIGRATION_JOURNAL,
                                               ROLLOUT_V84_MIGRATION_JOURNAL)
                             if (entry := path.with_name(name)).exists()), None)
        if journal_path is not None:
            validate_frozen_rollout_storage_target(journal_path)
            if startup_preview:
                requires_upgrade = True
                continue  # 独立 Thread 的发布由其 owner 在首次实际访问时继续。
            raise RuntimeError(f"该 Thread 已有独立 Rollout 升级记录；请先访问 Thread 完成原计划: {path}")
        jsonl = path.with_name("rollout.jsonl")
        with closing(_readonly(path)) as source:
            version = _rollout_index_version(source, path, session_id, thread_id)
            if version < 85 and version in {40, 41, *ROLLOUT_STORAGE_UPGRADES}:
                require_settled_legacy_thread_inputs(source, jsonl=jsonl)
        requires_upgrade |= version != ROLLOUT_SCHEMA_VERSION
        if version == 41:
            notices.append((path, partial(upgrade_rollout_v41, jsonl=jsonl)))
        elif version in ROLLOUT_STORAGE_UPGRADES:
            if check_detail_access:
                require_migration_directory_readable(path.with_name("context-plan-details"))
            _, upgrade = ROLLOUT_STORAGE_UPGRADES[version]
            storage.append((path, partial(upgrade, jsonl=jsonl)))
            oldest_storage_version = min(oldest_storage_version, version)
        elif version not in {40, ROLLOUT_SCHEMA_VERSION}:
            raise UnsupportedHistorySchemaError(f"会话历史升级不支持 rollout v{version}，保留原件: {path}")
    return RolloutSchemaPreflight(
        SessionHistoryPlan(workspace, tuple(notices), (), _THREAD_NOTICES_SOURCE) if notices else None,
        SessionHistoryPlan(workspace, tuple(storage), (), ROLLOUT_STORAGE_UPGRADES[oldest_storage_version][0]) if storage else None,
        requires_upgrade,
    )


def preview_thread_notices(workspace: Path) -> SessionHistoryPlan | None:
    return preview_rollout_schema_upgrades(workspace).notices


def preview_rollout_storage(workspace: Path) -> SessionHistoryPlan | None:
    return preview_rollout_schema_upgrades(workspace).storage


def preview_session_control_versions(workspace: Path) -> tuple[tuple[Path, int, str, str], ...]:
    """通过当前 Catalog 只读定位控制库，供同一次启动的多个预检复用。"""
    versions = []
    for session_id, main, control in _registered_session_controls(workspace, allow_older_catalog=True):
        with closing(_readonly(control)) as source:
            version = source.execute("PRAGMA user_version").fetchone()[0]
            if 25 <= version <= SessionControlStore.SCHEMA_VERSION:
                pending = unsettled_legacy_communication(source, schema_version=version)
                if pending is not None:
                    raise UnsupportedHistorySchemaError(f"旧 Thread 通信尚未结算，保留原件: {pending} ({control})")
            versions.append((control, version, session_id, main))
    return tuple(versions)


def preview_thread_reasoning_effort(
    workspace: Path, *, sources: tuple[tuple[Path, int, str, str], ...] | None = None,
) -> SessionHistoryPlan | None:
    """把已交付的 control v27／v28 升到 v29。"""
    if sources is None:
        sources = preview_session_control_versions(workspace)
    databases = []
    for control, version, _, _ in sources:
        if version in {*_DIRECTORY_UPGRADE_SOURCES, SessionControlStore.SCHEMA_VERSION}:
            continue
        if version not in {27, 28}:
            raise UnsupportedHistorySchemaError(
                f"Thread 思考强度升级不支持控制库 v{version}，保留原件: {control}"
            )
        databases.append((control, upgrade_control_to_v29))
    return SessionHistoryPlan(
        workspace, tuple(databases), (), _THREAD_REASONING_EFFORT_SOURCE,
    ) if databases else None


def preview_thread_deletion(
    workspace: Path, *, sources: tuple[tuple[Path, int, str, str], ...] | None = None,
) -> SessionHistoryPlan | None:
    if sources is None:
        sources = preview_session_control_versions(workspace)
    databases = []
    oldest_version = 33
    for control, version, session_id, main in sources:
        if version not in _DIRECTORY_UPGRADE_SOURCES:
            continue
        with closing(_readonly(control)) as source:
            if source.execute("PRAGMA user_version").fetchone()[0] != version:
                raise UnsupportedHistorySchemaError(f"控制库预检期间结构已改变，保留原件: {control}")
            _require_thread_deletion_source(source, control, version)
            states = _directory_sources(source, control, version, session_id, main)
            databases.append((control, partial(_upgrade_directory_candidate, version=version, states=states)))
            oldest_version = min(oldest_version, version)
    source_commit = {
        29: _THREAD_DELETION_SOURCE, 30: _PRECISE_THREAD_DELETION_SOURCE, 33: _INSIDERS_123_CONTROL_SOURCE,
    }[oldest_version]
    return SessionHistoryPlan(workspace, tuple(databases), (), source_commit) if databases else None


def _directory_sources(
    source: sqlite3.Connection, control: Path, version: int, session_id: str, main: str,
) -> dict[str, DirectoryActivity]:
    """沿原升级预检核对已发布历史。绝不为只读目录升级、创建或重放 Rollout。"""
    has_deletion = version >= 30
    reports = {row[0]: (row[1], row[2]) for row in source.execute(
        "SELECT i.thread_id,i.execution_binding_id,i.state FROM thread_execution_intents i "
        "JOIN thread_catalog t USING(thread_id) WHERE t.kind='child'" + (" AND t.deletion_revision IS NULL" if has_deletion else "")
    )}
    states = {}
    for thread_id, path in _registered_session_rollouts(source, control, main):
        if has_deletion and source.execute(
            "SELECT 1 FROM thread_catalog WHERE thread_id=? AND deletion_revision IS NOT NULL", (thread_id,),
        ).fetchone():
            continue
        with closing(_readonly(path)) as rollout:
            schema = _rollout_index_version(rollout, path, session_id, thread_id)
            if schema not in {40, 41, *ROLLOUT_STORAGE_UPGRADES, ROLLOUT_SCHEMA_VERSION}:
                raise UnsupportedHistorySchemaError(f"Thread 目录无法核实 Rollout v{schema}，保留原件: {path}")
            report_id, _ = reports.get(thread_id, (None, None))
            states[thread_id] = read_directory_activity(
                rollout, session_id, thread_id, report_id,
                deferred_version=None if schema == ROLLOUT_SCHEMA_VERSION else schema,
            )
    for thread_id, (_, status) in reports.items():
        if status == "bound" and (thread_id not in states or states[thread_id].report_outcome is None):
            raise UnsupportedHistorySchemaError(f"Thread 原委派报告缺少历史，保留原件: {thread_id}")
    return states


def _upgrade_directory_candidate(
    connection: sqlite3.Connection, *, version: int, states: dict[str, DirectoryActivity],
) -> None:
    if version != 33:
        _THREAD_DELETION_UPGRADES[version](connection)
    initialize_directory(connection, states)


def _require_thread_deletion_source(connection: sqlite3.Connection, control: Path, version: int) -> None:
    if version == 33:
        if not validate_control_v33(connection):
            raise UnsupportedHistorySchemaError(f"控制库与已发布的 v33 结构不符，保留原件: {control}")
        return
    try:
        require_control_upgrade_source(connection)
        if version == 30:
            require_v30_delete_receipt_targets(connection)
    except UnmappedControlHistoryError as error:
        raise UnsupportedHistorySchemaError(f"{error}，保留原件: {control}") from error


def _upgrade_deleting_control(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version in {27, 28}:
        upgrade_control_to_v29(connection)
        version = 29
    # 已删除会话只恢复原删除收尾，不再发布可见目录。
    _upgrade_directory_candidate(connection, version=version, states={})


def preview_pending_delete_controls(workspace: Path) -> SessionHistoryPlan | None:
    """升级旧计划漏掉的已提交删除；已完成的历史升级回执保留原件。"""
    box = workspace / ".bkyd"
    catalog = box / "navigation/session-catalog.sqlite"
    if not catalog.exists():
        return None
    databases = []
    with closing(_readonly(catalog)) as source:
        if source.execute("PRAGMA user_version").fetchone()[0] != SessionCatalogStore.SCHEMA_VERSION:
            return None
        for record in read_pending_subtree_deletes(source, read_workspace_id(workspace)):
            if record.state == "preparing":
                continue
            for session_id, locator in record.frozen_session_locators.items():
                node = source.execute(
                    "SELECT created_at, storage_relative_locator, main_thread_id FROM nodes "
                    "WHERE node_id=? AND workspace_id=? AND kind='session' AND state='deleting'",
                    (session_id, record.workspace_id),
                ).fetchone()
                if node is None or node["storage_relative_locator"] != locator:
                    raise ValueError(f"待收尾删除与会话目录登记不符，保留原件: {session_id}")
                validate_session_storage_identity(session_id, datetime.fromisoformat(node["created_at"]), locator)
                original = box / locator
                isolated = session_delete_isolation_directory(
                    box / "sessions", record.subtree_delete_idempotency_key, session_id,
                )
                # rename 后、记录进度前也可能中断；只按原删除 ID 核对两个权威位置。
                if session_id in record.drained_session_ids or isolated.exists() or isolated.is_symlink():
                    if original.exists() or original.is_symlink():
                        raise ValueError(f"待收尾删除的原目录与隔离状态冲突，保留原件: {session_id}")
                    control = isolated / CONTROL_DATABASE_NAME
                else:
                    control = original / CONTROL_DATABASE_NAME
                if not control.exists():
                    # 没有可迁移的库；原删除 owner 仍负责报告与重试该次收尾。
                    continue
                if not control.is_file() or control.resolve() != control:
                    raise ValueError(f"待收尾删除控制库与登记来源不符，保留原件: {control}")
                with closing(_readonly(control)) as before:
                    version = before.execute("PRAGMA user_version").fetchone()[0]
                    if version == SessionControlStore.SCHEMA_VERSION:
                        continue
                    if version not in {27, 28, *_DIRECTORY_UPGRADE_SOURCES}:
                        raise UnsupportedHistorySchemaError(f"待收尾删除不支持控制库 v{version}，保留原件: {control}")
                    _require_thread_deletion_source(before, control, version)
                    main = before.execute("SELECT thread_id FROM thread_catalog WHERE kind='main'").fetchall()
                    if [row[0] for row in main] != [node["main_thread_id"]]:
                        raise ValueError(f"待收尾删除控制库与主 Thread 不符，保留原件: {session_id}")
                databases.append((control, _upgrade_deleting_control))
    return SessionHistoryPlan(workspace, tuple(databases), (), _SESSION_NAMING_SOURCE) if databases else None


def _registered_session_controls(
    workspace: Path, *, allow_older_catalog: bool = False,
) -> Iterator[tuple[str, str, Path]]:
    """仅枚举 catalog 已发布会话（含归档），不扫描隔离目录或恢复中制品。"""
    box = workspace / ".bkyd"
    catalog = box / "navigation/session-catalog.sqlite"
    if not catalog.exists():
        return None
    with closing(_readonly(catalog)) as source:
        catalog_version = source.execute("PRAGMA user_version").fetchone()[0]
        # v17 的会话定位字段与当前版一致，启动预检仍可核验已有控制库和历史。
        if catalog_version not in {17, SessionCatalogStore.SCHEMA_VERSION}:
            if allow_older_catalog:
                return  # 旧目录先由归档或工作区复制阶段发布。
            raise ValueError(f"Rollout 索引维护要求当前会话目录: {catalog}")
        sessions = source.execute(
            "SELECT node_id,created_at,storage_relative_locator,workspace_id,main_thread_id "
            "FROM nodes WHERE kind='session' AND state='active' ORDER BY node_id"
        ).fetchall()
    workspace_id = read_workspace_id(workspace) if sessions else None
    for session_id, created_at, locator, owner, main in sessions:
        validate_session_storage_identity(session_id, datetime.fromisoformat(created_at), locator)
        validate_thread_id(main)
        node = box / locator
        control = node / "session-control.sqlite"
        if owner != workspace_id or not control.is_file() or control.resolve() != control:
            raise ValueError(f"会话控制库与登记来源不符，保留原件: {control}")
        yield session_id, main, control


def _registered_rollout_indexes(workspace: Path) -> Iterator[tuple[str, str, Path]]:
    """只定位已发布 Thread，含已归档会话和 Thread。"""
    for session_id, main, control in _registered_session_controls(workspace):
        with closing(_readonly(control)) as threads:
            version = threads.execute("PRAGMA user_version").fetchone()[0]
            if version not in {25, 27, 28, *_DIRECTORY_UPGRADE_SOURCES, SessionControlStore.SCHEMA_VERSION}:
                raise ValueError(f"Rollout 索引预检不支持控制库 v{version}，保留原件: {control}")
            paths = _registered_session_rollouts(threads, control, main)
        for thread_id, path in paths:
            yield session_id, thread_id, path


def _registered_session_rollouts(
    threads: sqlite3.Connection, control: Path, main: str,
) -> tuple[tuple[str, Path], ...]:
    threads.row_factory = sqlite3.Row
    rows = threads.execute("SELECT thread_id,kind FROM thread_catalog ORDER BY thread_id").fetchall()
    if [row["thread_id"] for row in rows if row["kind"] == "main"] != [main]:
        raise ValueError(f"控制库与 catalog 主 Thread 不一致，保留原件: {control}")
    paths = []
    for row in rows:
        thread_id = row["thread_id"]
        locator = (f"threads/{main}" if thread_id == main
                   else read_published_child_thread_locator(threads, thread_id))
        path = control.parent / locator / "rollout/index.sqlite"
        jsonl = path.with_name("rollout.jsonl")
        if not path.exists() and not jsonl.exists():
            continue  # 从未执行过的 Thread 尚未初始化 rollout。
        if (not path.is_file() or not jsonl.is_file()
                or path.resolve() != path or jsonl.resolve() != jsonl):
            raise ValueError(f"rollout 与登记来源不符，保留原件: {path}")
        paths.append((thread_id, path))
    return tuple(paths)


def preview_session_history(workspace: Path) -> SessionHistoryPlan | None:
    """只从已登记的 catalog 及 main Thread 读取来源，不扫盘补身份。"""
    root = workspace / ".bkyd"
    catalog = root / "navigation/session-catalog.sqlite"
    if not catalog.exists():
        return None
    with closing(_readonly(catalog)) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version in {12, SessionCatalogStore.SCHEMA_VERSION}:
            return None
        validate_catalog_v11(connection)
        sessions = connection.execute("SELECT * FROM nodes WHERE kind='session'").fetchall()
    databases: list[tuple[Path, Callable[[sqlite3.Connection], None]]] = [(catalog, upgrade_catalog_v11)]
    traces: list[tuple[Path, str, str]] = []
    for session in sessions:
        session_id, thread_id = session["node_id"], session["main_thread_id"]
        locator = session["storage_relative_locator"]
        validate_session_storage_identity(session_id, datetime.fromisoformat(session["created_at"]), locator)
        node = root / locator
        if node.is_symlink() or not node.is_dir() or node.resolve() != node:
            raise ValueError(f"旧 catalog 定位的会话目录缺失或被替换，保留原件: {node}")
        control = node / "session-control.sqlite"
        with closing(_readonly(control)) as connection:
            validate_control_v18(connection)
            threads = connection.execute("SELECT thread_id,kind FROM thread_catalog").fetchall()
            if [tuple(row) for row in threads] != [(thread_id, "main")]:
                raise ValueError("固定来源升级尚未登记 child Thread 恢复合同，保留原件")
        databases.append((control, upgrade_control_v18))
        rollout = node / "threads" / thread_id / "rollout/index.sqlite"
        jsonl = rollout.with_name("rollout.jsonl")
        if rollout.exists():
            with closing(_readonly(rollout)) as connection:
                validate_rollout_v26(connection, jsonl, session_id=session_id, thread_id=thread_id)
            databases.append((rollout, partial(upgrade_rollout_v26, jsonl_path=jsonl, session_id=session_id, thread_id=thread_id)))
        trace = node / "logs/traces"
        if (trace / "trace.sqlite").exists():
            raise ValueError(f"固定来源不能混用 Trace JSONL 与 SQLite，保留原件: {trace}")
        if any((trace / name).exists() for name in LEGACY_FILES):
            for _record in iter_v1_trace(trace, session_id=session_id, main_thread_id=thread_id):
                pass
            traces.append((trace, session_id, thread_id))
    return SessionHistoryPlan(workspace, tuple(databases), tuple(traces))


def preview_queue_dispatch(workspace: Path) -> SessionHistoryPlan | None:
    """显式授权的 dev v20/v34 来源；只沿权威 catalog 定位，不自动扩展支持范围。"""
    root = workspace / ".bkyd"
    with closing(_readonly(root / "navigation/session-catalog.sqlite")) as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 12:
            raise ValueError("队列语义转换要求当前会话 catalog v12")
        sessions = connection.execute("SELECT * FROM nodes WHERE kind='session'").fetchall()
    databases: list[tuple[Path, Callable[[sqlite3.Connection], None]]] = []
    for session in sessions:
        session_id, thread_id = session["node_id"], session["main_thread_id"]
        locator = session["storage_relative_locator"]
        validate_session_storage_identity(session_id, datetime.fromisoformat(session["created_at"]), locator)
        node = root / locator
        if node.is_symlink() or not node.is_dir() or node.resolve() != node:
            raise ValueError(f"catalog 定位的会话目录缺失或被替换，保留原件: {node}")
        control = node / "session-control.sqlite"
        with closing(_readonly(control)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != 21:
                validate_control_v20(connection)
                databases.append((control, upgrade_control_v20))
            threads = connection.execute("SELECT thread_id,kind FROM thread_catalog").fetchall()
            if [tuple(row) for row in threads] != [(thread_id, "main")]:
                raise ValueError("本次授权的队列转换来源只包含 main Thread，保留原件")
        rollout = node / "threads" / thread_id / "rollout/index.sqlite"
        if rollout.exists():
            jsonl = rollout.with_name("rollout.jsonl")
            with closing(_readonly(rollout)) as connection:
                version = connection.execute("SELECT schema_version FROM database_meta WHERE singleton_id=1").fetchone()[0]
                if version == 35:
                    continue
                validate_rollout_v34(connection, jsonl, session_id=session_id, thread_id=thread_id)
            databases.append((rollout, partial(upgrade_rollout_v34, jsonl_path=jsonl, session_id=session_id, thread_id=thread_id)))
    return SessionHistoryPlan(workspace, tuple(databases), (), _QUEUE_DISPATCH_SOURCE) if databases else None


def _prepare(plan: SessionHistoryPlan, journal_name: str) -> SessionHistoryJournal:
    root = plan.workspace / ".bkyd"
    backup_root = root / "session-history-migrations" / uuid4().hex
    backup_root.mkdir(parents=True, mode=0o700)
    assets: list[MigrationAsset] = []
    discarded: list[dict[str, object]] = []

    def asset(path: Path, before: Path, after: Path) -> None:
        assets.append({"kind": "file", "path": str(path), "before": str(before), "after": str(after),
                       "before_digest": _digest(before), "after_digest": _digest(after)})

    for index, (path, convert) in enumerate(plan.databases):
        _checkpoint(path)
        old_details = path.with_name("context-plan-details")
        convert_body = False
        if journal_name == ROLLOUT_STORAGE_JOURNAL:
            with closing(_readonly(path)) as original:
                version, = original.execute("SELECT schema_version FROM database_meta WHERE singleton_id=1").fetchone()
                convert_body = version < 91
        details_digest = _directory_digest(old_details) if convert_body else None
        before, after = backup_root / f"db-{index}.before.sqlite", backup_root / f"db-{index}.after.sqlite"
        atomic_write(before, path.read_bytes(), 0o600)
        atomic_write(after, before.read_bytes(), 0o600)
        if convert_body:
            jsonl = path.with_name("rollout.jsonl")
            jsonl_before = backup_root / f"db-{index}.before.jsonl"
            jsonl_after = backup_root / f"db-{index}.after.jsonl"
            atomic_write(jsonl_before, jsonl.read_bytes(), 0o600)
        with closing(sqlite3.connect(after)) as candidate:
            candidate.row_factory = sqlite3.Row
            convert(candidate)
            if convert_body:
                finish_rollout_upgrade(candidate, jsonl=jsonl_before, destination=jsonl_after)
                asset(jsonl, jsonl_before, jsonl_after)
        asset(path, before, after)
        if details_digest is not None:
            # 待候选通过校验并发布后，整体移动旧目录到同一迁移备份。
            assets.append({
                "kind": "directory_move", "path": str(old_details),
                "before": str(backup_root / f"db-{index}.context-plan-details"),
                "after": str(backup_root / "absent"),
                "before_digest": details_digest, "after_digest": None,
            })
    for index, (path, session_id, thread_id) in enumerate(plan.rollouts):
        jsonl = path.with_name("rollout.jsonl")
        index_before, index_after = backup_root / f"rollout-{index}.before.sqlite", backup_root / f"rollout-{index}.after.sqlite"
        jsonl_before, jsonl_after = backup_root / f"rollout-{index}.before.jsonl", backup_root / f"rollout-{index}.after.jsonl"
        _checkpoint(path)
        atomic_write(index_before, path.read_bytes(), 0o600)
        atomic_write(index_after, index_before.read_bytes(), 0o600)
        atomic_write(jsonl_before, jsonl.read_bytes(), 0o600)
        convert_canonical_v3(jsonl_before, jsonl_after)
        with closing(sqlite3.connect(index_after)) as candidate:
            upgrade_rollout_v36(candidate, jsonl_after, session_id=session_id, thread_id=thread_id)
        asset(jsonl, jsonl_before, jsonl_after)
        asset(path, index_before, index_after)
    for index, (directory, session_id, thread_id) in enumerate(plan.traces):
        before = backup_root / f"trace-{index}.before"
        for name in LEGACY_FILES:
            path = directory / name
            if path.exists():
                atomic_write(before / name, path.read_bytes(), 0o600)
        after = backup_root / f"trace-{index}.after.sqlite"
        counts = convert_trace_v1(before, after, session_id=session_id, main_thread_id=thread_id)
        upgrade_trace_schema(after)
        if counts:
            discarded.append({"session_id": session_id, "counts": counts})
        asset(directory / "trace.sqlite", backup_root / "absent", after)
        for name in LEGACY_FILES:
            asset(directory / name, before / name, backup_root / "absent")
    fsync_directory(backup_root)
    fsync_directory(backup_root.parent)
    format_notice = {
        _SESSION_NAMING_SOURCE: "备份 control v27 与 rollout v40，增加命名字段、Thread 思考强度列和派生索引；不改 canonical JSONL。",
        _THREAD_NOTICES_SOURCE: "备份 rollout v41，增加提示确认表；不改 canonical JSONL。",
        _THREAD_REASONING_EFFORT_SOURCE: "备份 control v28，仅增加 Thread 思考强度列；消息、检查点与 canonical JSONL 不改写。",
        _THREAD_DELETION_SOURCE: "备份 control v29／v30，升级 Thread 删除、Fork 引用索引和统一信箱，保留消息身份、顺序和正文。",
        _PRECISE_THREAD_DELETION_SOURCE: "备份 control v30，保留原删除回执和收尾状态，升级 Fork 索引及统一信箱。",
        _INSIDERS_123_CONTROL_SOURCE: "备份 control v33，从已登记历史初始化 Thread 目录，保留原通信、删除回执和 Rollout 正文。",
        _TASK_TURNS_SOURCE: "完整原始 SQLite 和 JSONL 保存在 backup_root；只改写 canonical envelope 版本，保留正文与偏移。",
        _THREAD_COLLABORATION_SOURCE: "保留原通信 ID、载荷摘要、租约和回执；不改写消息正文。",
        _WORKSPACE_COPY_SOURCE: "保留目录、创建意图、冻结缓存路由及线程身份；不改写消息正文。",
        _SESSION_ARCHIVE_SOURCE: "原会话目录和控制库保存在 backup_root；消息正文与 Trace 不重写。",
        _FORK_INDEX_SOURCE: "只补建 v37 rollout 定位索引，保留原始 SQLite，消息正文与提交偏移不变。",
        _REQUEST_BUDGET_INDEX_SOURCE: "只补建 v37 输入用量索引，保留原始 SQLite，消息正文与提交偏移不变。",
        _REPLAY_HEADER_INDEX_SOURCE: "将 rollout SQLite v37 升至 v38 并保留原库，消息正文与提交偏移不变。",
        _TURNLESS_EXECUTION_INDEX_SOURCE: "将 rollout SQLite v38 升至 v39 并保留原库，消息正文与提交偏移不变。",
    }.get(plan.source_commit, "原 catalog 创建意图和 preimage、SQLite 与 Trace JSONL 全部保存在 backup_root；消息及请求正文不重写。")
    if journal_name == ROLLOUT_STORAGE_JOURNAL:
        format_notice = "备份原始 rollout SQLite、JSONL 和已登记的旧详情，成套转换 Item 格式与历史坐标。"
    if journal_name == PENDING_DELETE_CONTROL_JOURNAL:
        format_notice = "备份并升级待收尾删除的旧控制库至 v34。保留原删除 journal 和历史内容。"
    return {"format_version": 1, "action": "session-history",
            "state": "prepared", "workspaces": [str(plan.workspace)],
            "source_commit": plan.source_commit, "discarded_trace_events": discarded,
            "assets": assets, "backup_root": str(backup_root), "settings": None,
            "guards": [str(root / "state/workspace.sqlite"), str(root / "workspace.jsonc")],
            "databases": [], "format_notice": format_notice}


def preview_thread_selection(workspace: Path) -> SessionHistoryPlan:
    box = workspace / ".bkyd"
    catalog = box / "navigation/session-catalog.sqlite"
    workspace_id = read_workspace_id(workspace)
    databases: list[tuple[Path, Callable[[sqlite3.Connection], None]]] = []
    with closing(_readonly(catalog)) as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 13:
            raise ValueError(f"Thread 选择转换只接受 catalog v13: {catalog}")
        if (connection.execute("SELECT 1 FROM nodes WHERE state<>'active'").fetchone()
                or connection.execute("SELECT 1 FROM session_creation_records WHERE state='preparing'").fetchone()
                or connection.execute(
                    "SELECT 1 FROM fork_source_captures WHERE state NOT IN ('materialized','aborted') "
                    "OR export_release_state='pending'"
                ).fetchone()):
            raise ValueError(f"dev 会话创建、删除或 fork 尚未结算: {workspace}")
        for row in connection.execute(
            "SELECT node_id, main_thread_id, created_at, storage_relative_locator, workspace_id, "
            "current_agent_id, current_model_plan_id FROM nodes WHERE kind='session'"
        ):
            session_id, thread_id, created, locator, owner, agent_id, model_plan_id = row
            validate_session_storage_identity(session_id, datetime.fromisoformat(created), locator)
            node = box / locator
            path = node / "session-control.sqlite"
            if owner != workspace_id or not path.is_file() or path.resolve() != path:
                raise ValueError(f"会话控制库与登记来源不符: {path}")
            if (node / "pending_requests.json").exists():
                raise ValueError(f"旧待执行请求须由原运行时结算后再转换: {node}")
            databases.append((path, partial(upgrade_control_v22, path=path, main_thread_id=thread_id,
                                            agent_id=agent_id, model_plan_id=model_plan_id)))
    databases.append((catalog, partial(upgrade_catalog_v13, path=catalog)))
    return SessionHistoryPlan(workspace, tuple(databases), (), "436395bfd48c5558ea8acdd14d7cfdeb11292f69")


def preview_task_turns(workspace: Path) -> SessionHistoryPlan:
    box = workspace / ".bkyd"
    workspace_id = read_workspace_id(workspace)
    with closing(_readonly(box / "navigation/session-catalog.sqlite")) as catalog:
        if catalog.execute("PRAGMA user_version").fetchone()[0] != 14:
            raise ValueError("任务 Turn 转换需要原 catalog v14")
        if (catalog.execute("SELECT 1 FROM nodes WHERE state<>'active'").fetchone()
                or catalog.execute("SELECT 1 FROM session_creation_records WHERE state='preparing'").fetchone()
                or catalog.execute(
                    "SELECT 1 FROM fork_source_captures WHERE state NOT IN ('materialized','aborted') "
                    "OR export_release_state='pending'"
                ).fetchone()):
            raise ValueError("须在旧实例结算会话创建、删除及 fork 后才能转换")
        sessions = catalog.execute("SELECT * FROM nodes WHERE kind='session' ORDER BY node_id").fetchall()
    databases: list[tuple[Path, Callable[[sqlite3.Connection], None]]] = []
    rollouts: list[tuple[Path, str, str]] = []
    for session in sessions:
        session_id, main, locator = session["node_id"], session["main_thread_id"], session["storage_relative_locator"]
        validate_session_storage_identity(session_id, datetime.fromisoformat(session["created_at"]), locator)
        node = box / locator
        control = node / "session-control.sqlite"
        if session["workspace_id"] != workspace_id or control.resolve() != control:
            raise ValueError(f"控制库与 catalog 定位不符: {control}")
        databases.append((control, upgrade_control_v23))
        with closing(_readonly(control)) as original, closing(sqlite3.connect(":memory:")) as candidate:
            original.backup(candidate)
            upgrade_control_v23(candidate)
            threads = original.execute("SELECT thread_id,kind FROM thread_catalog ORDER BY thread_id").fetchall()
        if [row["thread_id"] for row in threads if row["kind"] == "main"] != [main]:
            raise ValueError(f"控制库与 catalog 主 Thread 不一致: {session_id}")
        for thread_id, _kind in threads:
            validate_thread_id(thread_id)
            path = node / "threads" / thread_id / "rollout/index.sqlite"
            jsonl = path.with_name("rollout.jsonl")
            if path.exists() or jsonl.exists():
                if path.resolve() != path or jsonl.resolve() != jsonl:
                    raise ValueError(f"rollout 路径被替换: {path}")
                with closing(_readonly(path)) as connection:
                    validate_rollout_v36(connection, jsonl, session_id=session_id, thread_id=thread_id)
                rollouts.append((path, session_id, thread_id))
    return SessionHistoryPlan(workspace, tuple(databases), (), _TASK_TURNS_SOURCE, tuple(rollouts))


def migrate_thread_rollout(workspace: Path, index: Path, session_id: str, thread_id: str) -> None:
    """持有该 Thread 的独占 rollout 锁时，复用停写迁移的备份和发布原语。"""
    sources = {
        40: (_SESSION_NAMING_SOURCE, upgrade_rollout_v40),
        41: (_THREAD_NOTICES_SOURCE, upgrade_rollout_v41),
        **ROLLOUT_STORAGE_UPGRADES,
    }
    for name in (ROLLOUT_V84_MIGRATION_JOURNAL, ROLLOUT_V85_MIGRATION_JOURNAL, ROLLOUT_V86_MIGRATION_JOURNAL, ROLLOUT_V91_MIGRATION_JOURNAL, ROLLOUT_STORAGE_JOURNAL):
        journal_path = index.with_name(name)
        if not journal_path.exists():
            continue
        journal = cast(SessionHistoryJournal, json.loads(journal_path.read_bytes()))
        validate_frozen_rollout_storage_target(journal_path, journal)
        paths = [str(index)]
        journal_files = [entry["path"] for entry in journal["assets"] if entry["kind"] == "file"]
        if name in {ROLLOUT_V91_MIGRATION_JOURNAL, ROLLOUT_STORAGE_JOURNAL} and len(journal_files) == 2:
            paths.insert(0, str(index.with_name("rollout.jsonl")))
        if (
            journal["format_version"] != 1 or journal["workspaces"] != [str(workspace)]
            or journal["source_commit"] not in {source for source, _ in sources.values()}
            or journal_files != paths
            or journal["state"] not in {"prepared", "applying", "completed"}
        ):
            raise RuntimeError(f"Thread Rollout 升级记录与当前存储不符，保留原件: {journal_path}")
        _publish_thread_rollout(index, journal_path, journal)
        if name == ROLLOUT_STORAGE_JOURNAL:
            return
    require_settled_config_migration(index)
    jsonl = index.with_name("rollout.jsonl")
    with closing(_readonly(index)) as source:
        version = _rollout_index_version(source, index, session_id, thread_id)
        if version < 85 and version in sources:
            require_settled_legacy_thread_inputs(source, jsonl=jsonl)
    if version == ROLLOUT_SCHEMA_VERSION:
        return
    if version not in sources:
        raise UnsupportedHistorySchemaError(f"无独立升级入口的 Rollout v{version}，保留原件: {index}")
    if not jsonl.is_file() or jsonl.is_symlink():
        raise ValueError(f"Thread Rollout 正文文件缺失或非法，保留原件: {jsonl}")
    source_commit = sources[version][0]
    steps = [sources[next_version][1] for next_version in range(version, 43)] if version < 42 else [sources[version][1]]

    def convert(connection: sqlite3.Connection) -> None:
        for step in steps:
            step(connection, jsonl=jsonl)

    plan = SessionHistoryPlan(workspace, ((index, convert),), (), source_commit)
    journal = _prepare(plan, ROLLOUT_STORAGE_JOURNAL)
    journal["guards"] = []
    atomic_write(journal_path, _json_bytes(journal), 0o600)
    _publish_thread_rollout(index, journal_path, journal)


def _publish_thread_rollout(index: Path, journal_path: Path, journal: SessionHistoryJournal) -> None:
    if journal["state"] != "completed":
        _checkpoint(index)
        _publish(journal_path, journal, {}, restore=False)
    # 完成回执随备份保留。先清除指针，再归档回执，任一步中断都可重入。
    for asset in journal["assets"]:
        if asset["kind"] == "file":
            config_migration_marker(Path(asset["path"])).unlink(missing_ok=True)
    fsync_directory(index.parent)
    archived_journal = Path(journal["backup_root"]) / journal_path.name
    rename_entry_exclusive(journal_path, archived_journal)
    fsync_directory(archived_journal.parent)
    fsync_directory(index.parent)


def migrate_session_history(
    workspace: Path, *, restore: bool = False, queue_dispatch: bool = False, thread_selection: bool = False,
    task_turns: bool = False, archive: bool = False, fork_indexes: bool = False, request_budget_index: bool = False,
    replay_header_index: bool = False, turnless_execution_index: bool = False, thread_collaboration: bool = False,
    workspace_copy: bool = False, session_sibling_order: bool = False,
    session_naming: bool = False, thread_reasoning_effort: bool = False,
    pending_delete_control: bool = False, thread_notices: bool = False, thread_deletion: bool = False,
    rollout_storage: bool = False, include_naming_rollouts: bool = True,
    frozen_history_journal: str | None = None,
) -> dict[str, object] | None:
    workspace = workspace.expanduser().resolve()
    journal_name = ".session-history-migration.json"
    plan_builder = preview_session_history
    if queue_dispatch:
        journal_name = ".session-queue-dispatch-migration.json"
        plan_builder = preview_queue_dispatch
    if thread_selection:
        journal_name = ".session-thread-selection-migration.json"
        plan_builder = preview_thread_selection
    if task_turns:
        journal_name = ".session-task-turns-migration.json"
        plan_builder = preview_task_turns
    if archive:
        journal_name = SESSION_ARCHIVE_JOURNAL
        plan_builder = preview_session_archive
    if thread_collaboration:
        journal_name = THREAD_COLLABORATION_JOURNAL
        plan_builder = preview_thread_collaboration
    if workspace_copy:
        journal_name = WORKSPACE_COPY_JOURNAL
        plan_builder = preview_workspace_copy
    if session_sibling_order:
        journal_name = SESSION_SIBLING_ORDER_JOURNAL
        plan_builder = preview_session_sibling_order
    if fork_indexes:
        journal_name = FORK_INDEX_JOURNAL
        plan_builder = preview_fork_indexes
    if request_budget_index:
        journal_name = REQUEST_BUDGET_INDEX_JOURNAL
        plan_builder = preview_request_budget_index
    if replay_header_index:
        journal_name = REPLAY_HEADER_INDEX_JOURNAL
        plan_builder = preview_replay_header_index
    if turnless_execution_index:
        journal_name = TURNLESS_EXECUTION_INDEX_JOURNAL
        plan_builder = preview_turnless_execution_index
    if session_naming:
        journal_name = SESSION_NAMING_JOURNAL
        plan_builder = partial(preview_session_naming, include_rollouts=include_naming_rollouts)
    if thread_reasoning_effort:
        journal_name = THREAD_REASONING_EFFORT_JOURNAL
        plan_builder = preview_thread_reasoning_effort
    if thread_deletion:
        journal_name = THREAD_DELETION_JOURNAL
        plan_builder = preview_thread_deletion
    if pending_delete_control:
        journal_name = PENDING_DELETE_CONTROL_JOURNAL
        plan_builder = preview_pending_delete_controls
    if thread_notices:
        journal_name = THREAD_NOTICES_JOURNAL
        plan_builder = preview_thread_notices
    if rollout_storage:
        journal_name = ROLLOUT_STORAGE_JOURNAL
        plan_builder = preview_rollout_storage
    legacy_history_journals = ()
    if thread_deletion:
        legacy_history_journals = (LEGACY_THREAD_DELETION_JOURNAL, V33_THREAD_DELETION_JOURNAL)
    elif pending_delete_control:
        legacy_history_journals = (LEGACY_PENDING_DELETE_CONTROL_JOURNAL, V33_PENDING_DELETE_CONTROL_JOURNAL)
    elif rollout_storage:
        legacy_history_journals = (LEGACY_ROLLOUT_MANIFESTS_JOURNAL,)
    resume_legacy_history = frozen_history_journal is not None
    if frozen_history_journal is not None:
        journal_name = frozen_history_journal
    journal_path = workspace / ".bkyd" / journal_name
    with ExitStack() as stack:
        # 与真实 Workspace 启动共用同一进程 ownership；未停写时不创建备份或候选。
        _lock_databases([workspace / ".bkyd/state/workspace.sqlite"], stack)
        resumed_rollout = None
        if rollout_storage:
            previous_journal = journal_path.with_name(LEGACY_ROLLOUT_STORAGE_JOURNAL)
            if previous_journal.exists():
                previous_state = json.loads(previous_journal.read_bytes())["state"]
                if previous_state != "completed" and journal_path.exists():
                    raise ValueError(f"请先结算原 rollout 升级: {previous_journal}")
                if previous_state != "completed" or (restore and not journal_path.exists()):
                    journal_path = previous_journal
                    resume_legacy_history = True
            if not resume_legacy_history:
                for name in (ROLLOUT_V84_MIGRATION_JOURNAL, ROLLOUT_V85_MIGRATION_JOURNAL, ROLLOUT_V86_MIGRATION_JOURNAL, ROLLOUT_V91_MIGRATION_JOURNAL):
                    previous = journal_path.with_name(name)
                    if not previous.exists():
                        continue
                    old = cast(SessionHistoryJournal, json.loads(previous.read_bytes()))
                    if old["state"] != "completed" and journal_path.exists():
                        raise ValueError(f"请先结算原 rollout 升级: {previous}")
                    if old["state"] != "completed":
                        resumed_rollout = _finish_session_history(workspace, previous, old, restore=restore)
                        if resumed_rollout["state"] == "restored":
                            return resumed_rollout
                if restore and not journal_path.exists():
                    for name in (ROLLOUT_V91_MIGRATION_JOURNAL, ROLLOUT_V86_MIGRATION_JOURNAL, ROLLOUT_V85_MIGRATION_JOURNAL, ROLLOUT_V84_MIGRATION_JOURNAL):
                        previous = journal_path.with_name(name)
                        if previous.exists():
                            old = cast(SessionHistoryJournal, json.loads(previous.read_bytes()))
                            return _finish_session_history(workspace, previous, old, restore=True)
        journal = cast(SessionHistoryJournal | None, json.loads(journal_path.read_bytes()) if journal_path.exists() else None)
        for legacy_name in legacy_history_journals if not resume_legacy_history else ():
            legacy_journal = workspace / ".bkyd" / legacy_name
            if legacy_journal.exists() and json.loads(legacy_journal.read_bytes())["state"] != "completed":
                raise ValueError(f"请先沿启动入口结算原历史迁移: {legacy_journal}")
        if journal is None:
            if resume_legacy_history:
                raise ValueError(f"冻结的旧历史迁移计划缺失: {journal_path}")
            if restore:
                raise ValueError("没有可恢复的会话历史迁移原件")
            plan = plan_builder(workspace)
            if plan is None:
                return resumed_rollout
            journal = _prepare(plan, journal_name)
            atomic_write(journal_path, _json_bytes(journal), 0o600)
        return _finish_session_history(workspace, journal_path, journal, restore=restore)


def _finish_session_history(
    workspace: Path, journal_path: Path, journal: SessionHistoryJournal, *, restore: bool,
) -> dict[str, object]:
    if journal["format_version"] != 1:
        raise ValueError("会话历史迁移 journal 版本未知，保留原件")
    if journal["workspaces"] != [str(workspace)]:
        raise ValueError("会话历史迁移属于另一工作区，禁止重绑定")
    if journal["state"] == "restored" and not restore:
        raise ValueError("会话历史已显式回退，不自动反转原恢复方向")
    if journal_path.name in {
        ROLLOUT_STORAGE_JOURNAL, ROLLOUT_V84_MIGRATION_JOURNAL, ROLLOUT_V85_MIGRATION_JOURNAL, ROLLOUT_V86_MIGRATION_JOURNAL,
        ROLLOUT_V91_MIGRATION_JOURNAL,
    } and not restore:
        validate_frozen_rollout_storage_target(journal_path, journal)
    if restore or journal["state"] != "completed":
        # 先合入 WAL，再按冻结原件做 CAS，避免遗漏备份之后的已提交页。
        for entry in journal["assets"]:
            path = Path(entry["path"])
            if path.suffix == ".sqlite" and path.exists():
                _checkpoint(path)
        _publish(journal_path, journal, {}, restore=restore or journal["state"] == "restoring")
        for directory in {Path(asset["path"]).parent for asset in journal["assets"]}:
            fsync_directory(directory)
    return {"state": journal["state"], "backup_root": journal["backup_root"], "journal": str(journal_path),
            "source_commit": journal["source_commit"], "discarded_trace_events": journal["discarded_trace_events"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--restore", action="store_true")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--queue-dispatch", action="store_true", help="显式转换已授权的 dev 控制库 v20／历史索引 v34")
    source.add_argument("--thread-selection", action="store_true", help="显式转换已授权的 dev catalog v13／控制库 v22")
    source.add_argument("--task-turns", action="store_true", help="显式转换已授权的 dev control v23／rollout v36 与 JSONL v3")
    source.add_argument("--archive", action="store_true", help="预检或维护启动使用的 catalog v14／control v24 归档升级")
    source.add_argument("--workspace-copy", action="store_true", help="预检或恢复 catalog v15／control v26 工作区复制升级")
    source.add_argument("--session-sibling-order", action="store_true", help="预检或恢复会话目录 v17→v18 排序升级")
    source.add_argument("--fork-indexes", action="store_true", help="核对或恢复启动使用的 v37 Fork 索引维护")
    source.add_argument("--request-budget-index", action="store_true", help="显式补建 v37 输入用量索引并保留原库")
    source.add_argument("--replay-header-index", action="store_true", help="核对或恢复启动使用的 v37→v38 Replay header 索引升级")
    source.add_argument("--turnless-execution-index", action="store_true", help="核对或恢复启动使用的 v38→v39 无 Turn Item 执行索引升级")
    source.add_argument("--session-naming", action="store_true", help="预检或恢复 0.0.58 会话命名存储升级")
    source.add_argument("--thread-reasoning-effort", action="store_true", help="预检或恢复 Thread 思考强度列升级")
    source.add_argument("--thread-deletion", action="store_true",
                        help=f"预检或恢复已支持控制库 v29／v30／v33→v{SessionControlStore.SCHEMA_VERSION} 升级")
    source.add_argument("--pending-delete-control", action="store_true", help="预检或恢复待收尾删除的旧会话控制库升级")
    source.add_argument("--thread-notices", action="store_true", help="预检或恢复 rollout v41→v42 提示确认升级")
    source.add_argument("--rollout-storage", action="store_true", help=f"预检或恢复 rollout v42／v43／v82／v84／v85／v86→v{ROLLOUT_SCHEMA_VERSION} 存储升级")
    args = parser.parse_args()
    if args.preview:
        workspace = args.workspace.expanduser().resolve(strict=True)
        if args.rollout_storage:
            plan = preview_rollout_schema_upgrades(workspace, check_detail_access=True).storage
        elif args.thread_notices:
            plan = preview_thread_notices(workspace)
        elif args.pending_delete_control:
            plan = preview_pending_delete_controls(workspace)
        elif args.thread_deletion:
            plan = preview_thread_deletion(workspace)
        elif args.thread_reasoning_effort:
            plan = preview_thread_reasoning_effort(workspace)
        elif args.session_naming:
            plan = preview_session_naming(workspace)
        elif args.turnless_execution_index:
            plan = preview_turnless_execution_index(workspace)
        elif args.replay_header_index:
            plan = preview_replay_header_index(workspace)
        elif args.request_budget_index:
            plan = preview_request_budget_index(workspace)
        elif args.fork_indexes:
            plan = preview_fork_indexes(workspace)
        elif args.archive:
            plan = preview_session_archive(workspace)
        elif args.workspace_copy:
            plan = preview_workspace_copy(workspace)
        elif args.session_sibling_order:
            plan = preview_session_sibling_order(workspace)
        elif args.task_turns:
            plan = preview_task_turns(workspace)
        elif args.thread_selection:
            plan = preview_thread_selection(workspace)
            for path, convert in plan.databases:
                with closing(_readonly(path)) as before, closing(sqlite3.connect(":memory:")) as after:
                    before.backup(after)
                    convert(after)
        else:
            plan = preview_queue_dispatch(workspace) if args.queue_dispatch else preview_session_history(workspace)
        result = {"state": "preview", "databases": [str(path) for path, _ in plan.databases] if plan else [],
                  "traces": [str(path) for path, _, _ in plan.traces] if plan else []}
        if args.task_turns and plan is not None:
            result["rollouts"] = [str(path) for path, _, _ in plan.rollouts]
    else:
        result = migrate_session_history(args.workspace, restore=args.restore, queue_dispatch=args.queue_dispatch,
                                         thread_selection=args.thread_selection, task_turns=args.task_turns,
                                         archive=args.archive, fork_indexes=args.fork_indexes,
                                         request_budget_index=args.request_budget_index, replay_header_index=args.replay_header_index,
                                         turnless_execution_index=args.turnless_execution_index,
                                         workspace_copy=args.workspace_copy, session_sibling_order=args.session_sibling_order,
                                         session_naming=args.session_naming,
                                         thread_reasoning_effort=args.thread_reasoning_effort, thread_deletion=args.thread_deletion,
                                         pending_delete_control=args.pending_delete_control, thread_notices=args.thread_notices,
                                         rollout_storage=args.rollout_storage)
    print(json.dumps(result, ensure_ascii=False))
