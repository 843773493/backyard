"""保留原有显式选择和回执事实。仅新采用能提交已核验的视图范围。"""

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


# backyard.migrations:rollout.schema:89:90
# backyard.plan:rollout-storage
def upgrade_rollout_v89(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=89)
        migrate_schema_snapshot(
            connection, current_version=89, to_version=90, migration_name="v89_sqlite_to_v90_sqlite",
            migration_sql=load_sql(__package__, "v89_sqlite_to_v90_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
