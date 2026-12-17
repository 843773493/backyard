"""分离 checkpoint 的恢复态与已提交历史坐标。"""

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


def upgrade_rollout_v78(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=78)
        migrate_schema_snapshot(
            connection, current_version=78, to_version=79, migration_name="v78_sqlite_to_v79_sqlite",
            migration_sql=load_sql(__package__, "v78_sqlite_to_v79_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
