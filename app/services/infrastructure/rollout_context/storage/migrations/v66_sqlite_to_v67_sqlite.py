"""合并完全相同的冻结 Turn 坐标。"""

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


def upgrade_rollout_v66(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=66)
        migrate_schema_snapshot(
            connection, current_version=66, to_version=67, migration_name="v66_sqlite_to_v67_sqlite",
            migration_sql=load_sql(__package__, "v66_sqlite_to_v67_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
