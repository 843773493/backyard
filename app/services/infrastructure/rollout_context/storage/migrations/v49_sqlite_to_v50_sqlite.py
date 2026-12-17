"""压紧视图块和祖先索引，保留稳定视图 ID。"""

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


def upgrade_rollout_v49(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=49)
        size = jsonl.stat().st_size
        if validate_commit_boundary(connection, size) != size:
            raise ValueError(f"视图索引升级要求先恢复未提交的 rollout 尾部: {jsonl}")
        migrate_schema_snapshot(
            connection, current_version=49, to_version=50, migration_name="v49_sqlite_to_v50_sqlite",
            migration_sql=load_sql(__package__, "v49_sqlite_to_v50_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"视图索引升级候选完整性校验失败: {jsonl}")
