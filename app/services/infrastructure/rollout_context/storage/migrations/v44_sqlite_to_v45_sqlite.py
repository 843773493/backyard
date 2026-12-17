"""把重复的检查点证据转换为紧凑存储。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)


def upgrade_rollout_v44(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=44)
        size = jsonl.stat().st_size
        if validate_commit_boundary(connection, size) != size:
            raise ValueError(f"检查点存储升级要求先恢复未提交的 rollout 尾部: {jsonl}")
        invalid_source = connection.execute(
            "SELECT state.checkpoint_id FROM checkpoint_context_source_states state "
            "LEFT JOIN checkpoint_context_source_snapshots snapshot USING(checkpoint_id) "
            "WHERE snapshot.checkpoint_id IS NULL OR state.session_id<>snapshot.session_id "
            "OR state.thread_id<>snapshot.thread_id "
            "UNION ALL SELECT snapshot.checkpoint_id FROM checkpoint_context_source_snapshots snapshot "
            "WHERE snapshot.source_count<>(SELECT COUNT(*) FROM checkpoint_context_source_states state "
            "WHERE state.checkpoint_id=snapshot.checkpoint_id) LIMIT 1",
        ).fetchone()
        if invalid_source is not None:
            raise ValueError(f"检查点来源控制态 owner 或数量不一致: {invalid_source[0]}")
        migrate_schema_snapshot(
            connection, current_version=44, to_version=45, migration_name="v44_sqlite_to_v45_sqlite",
            migration_sql=load_sql(__package__, "v44_sqlite_to_v45_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"检查点存储候选 rollout 完整性校验失败: {jsonl}")
