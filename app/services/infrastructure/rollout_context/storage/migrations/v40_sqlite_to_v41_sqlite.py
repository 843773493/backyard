"""停写后回填旧 rollout 的首次输入事实及命名查询索引。"""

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
    BOUNDED_VIEW_TEXT_SQL,
    FIRST_HUMAN_TEXT_INDEX_SQL,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)


def validate_rollout_v40(connection: sqlite3.Connection, jsonl: Path) -> None:
    RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=40)
    size = jsonl.stat().st_size
    if validate_commit_boundary(connection, size) != size:
        raise ValueError(f"会话命名升级要求先恢复未提交的 rollout 尾部: {jsonl}")


def upgrade_rollout_v40(connection: sqlite3.Connection, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        validate_rollout_v40(connection, jsonl)
        migrate_schema_snapshot(
            connection, current_version=40, to_version=41, migration_name="v40_sqlite_to_v41_sqlite",
            migration_sql=BOUNDED_VIEW_TEXT_SQL + load_sql(
                "app.services.infrastructure.rollout_context.storage", "migrations/v40_sqlite_to_v41_sqlite.sql",
            ) + FIRST_HUMAN_TEXT_INDEX_SQL,
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"会话命名候选 rollout 完整性校验失败: {jsonl}")
