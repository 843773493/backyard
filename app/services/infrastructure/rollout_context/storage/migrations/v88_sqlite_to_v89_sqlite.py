"""在原维护候选中区分普通采用与精确重放，原有快照和摘要不变。"""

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


# backyard.migrations:rollout.schema:88:89
# backyard.plan:rollout-storage
def upgrade_rollout_v88(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=88)
        migrate_schema_snapshot(
            connection, current_version=88, to_version=89, migration_name="v88_sqlite_to_v89_sqlite",
            migration_sql=load_sql(__package__, "v88_sqlite_to_v89_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
