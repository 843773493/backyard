"""为已登记的 dev v37/v4 rollout 补建 Replay header 派生索引。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    CHECKPOINT_REWIND_SCHEMA_SQL,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)


def needs_checkpoint_rewind_index(
    connection: sqlite3.Connection, jsonl: Path, *, session_id: str, thread_id: str,
) -> bool:
    owner = connection.execute(
        "SELECT session_id,thread_id,schema_version,rollout_format_version,database_state "
        "FROM database_meta WHERE singleton_id=1",
    ).fetchone()
    if owner is not None and owner[2] in (38, 39) and tuple(owner) == (session_id, thread_id, owner[2], 4, "active"):
        return False
    if owner is None or tuple(owner) != (session_id, thread_id, 37, 4, "active"):
        raise ValueError(f"Replay 索引升级要求已提交的原 Thread rollout v37/v4，保留原件: {jsonl}")
    RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=37)
    size = jsonl.stat().st_size
    if validate_commit_boundary(connection, size) != size:
        raise ValueError(f"Replay 索引升级要求先恢复未提交的 rollout 尾部: {jsonl}")
    return True


def upgrade_rollout_v37(
    connection: sqlite3.Connection, jsonl: Path, *, session_id: str, thread_id: str,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if not needs_checkpoint_rewind_index(connection, jsonl, session_id=session_id, thread_id=thread_id):
            return
        migrate_schema_snapshot(
            connection, current_version=37, to_version=38, migration_name="v37_sqlite_to_v38_sqlite",
            migration_sql=CHECKPOINT_REWIND_SCHEMA_SQL, jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok" or connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError(f"Replay 索引候选完整性校验失败: {thread_id}")
