"""已封存的选段保持原归属。新请求按冻结目录共享不可变选段。"""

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


# backyard.migrations:rollout.schema:90:91
# backyard.plan:rollout-storage
def upgrade_rollout_v90(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=90)
        migrate_schema_snapshot(
            connection, current_version=90, to_version=91, migration_name="v90_sqlite_to_v91_sqlite",
            migration_sql=load_sql(__package__, "v90_sqlite_to_v91_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
