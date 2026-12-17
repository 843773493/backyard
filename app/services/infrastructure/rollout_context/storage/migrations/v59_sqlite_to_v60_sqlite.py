"""共享封存选择的贡献来源身份，保留原顺序及所有 locator。"""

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


def upgrade_rollout_v59(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=59)
        timestamp = utc_now_text()
        migrate_schema_snapshot(
            connection, current_version=59, to_version=60, migration_name="v59_sqlite_to_v60_sqlite",
            migration_sql=load_sql(__package__, "v59_sqlite_to_v60_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=timestamp,
        )
