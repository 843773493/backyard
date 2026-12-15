"""复用相同的上下文清单，退役重复的 draft ref 投影。"""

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


def upgrade_rollout_v42(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=42)
        size = jsonl.stat().st_size
        if validate_commit_boundary(connection, size) != size:
            raise ValueError(f"上下文清单升级要求先恢复未提交的 rollout 尾部: {jsonl}")
        if connection.execute("SELECT 1 FROM context_plans WHERE creation_json = '' LIMIT 1").fetchone():
            raise ValueError(f"v42 rollout 含空的初始上下文清单，保留原件: {jsonl}")
        migrate_schema_snapshot(
            connection, current_version=42, to_version=43, migration_name="v42_sqlite_to_v43_sqlite",
            migration_sql=load_sql(__package__, "v42_sqlite_to_v43_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"上下文清单候选 rollout 完整性校验失败: {jsonl}")
