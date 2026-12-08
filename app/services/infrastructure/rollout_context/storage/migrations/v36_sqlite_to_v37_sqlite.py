"""转换已结算的 v36 rollout 后审计完整 v4 历史。"""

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
from app.services.infrastructure.rollout_context.storage.schema import (
    TASK_TURN_SCHEMA_SQL,
)


def validate_rollout_v36(connection: sqlite3.Connection, jsonl_path: Path, *, session_id: str, thread_id: str) -> None:
    row = connection.execute(
        "SELECT session_id,thread_id,schema_version,rollout_format_version,database_state,committed_jsonl_offset "
        "FROM database_meta WHERE singleton_id=1"
    ).fetchone()
    if row is None or tuple(row[:5]) != (session_id, thread_id, 36, 3, "active"):
        raise ValueError(f"任务 Turn 转换只接受原 Thread 的活跃 v36/v3 rollout: {jsonl_path}")
    if row[5] != jsonl_path.stat().st_size:
        raise ValueError(f"旧 rollout 存在未结算 JSONL 尾部: {jsonl_path}")
    RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=36)
    if (connection.execute("SELECT 1 FROM execution_queue WHERE phase<>'terminal'").fetchone()
            or connection.execute("SELECT 1 FROM executions WHERE outcome='unknown' OR ("
                                  "execution_origin='user_turn' AND resumed_from_execution_id IS NOT NULL)").fetchone()
            or connection.execute("SELECT 1 FROM runtime_execution_wakeups WHERE state='pending'").fetchone()
            or connection.execute("SELECT 1 FROM execution_queue_pause").fetchone()):
        raise ValueError(f"旧 rollout 含未覆盖的恢复或派发状态: {jsonl_path}")


def upgrade_rollout_v36(connection: sqlite3.Connection, jsonl_path: Path, *, session_id: str, thread_id: str) -> None:
    validate_rollout_v36(connection, jsonl_path, session_id=session_id, thread_id=thread_id)
    migration = load_sql(
        "app.services.infrastructure.rollout_context.storage", "migrations/v36_sqlite_to_v37_sqlite.sql",
    ).replace("-- TASK_TURN_SCHEMA", TASK_TURN_SCHEMA_SQL)
    # 仅在候选库上替换整表结构，提交前核对所有现行外键引用。
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        migrate_schema_snapshot(
            connection, current_version=36, to_version=37, migration_name="v36_sqlite_to_v37_sqlite",
            migration_sql=migration, jsonl_path=jsonl_path, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok" or connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError(f"rollout 候选完整性校验失败: {thread_id}")
