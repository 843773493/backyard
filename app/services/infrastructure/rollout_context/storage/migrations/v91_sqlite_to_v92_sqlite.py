"""派生最终结果归执行，独立于主历史序号。"""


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

ROLLOUT_V91_SOURCE_COMMIT = "40433e39f1abc4cb3ed06db6f67bd27edc1ea329"


# backyard.migrations:rollout.schema:91:92
# backyard.source:ROLLOUT_V91_SOURCE_COMMIT
# backyard.plan:rollout-storage
def upgrade_rollout_v91(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=91)
        migrate_schema_snapshot(
            connection, current_version=91, to_version=92, migration_name="v91_sqlite_to_v92_sqlite",
            migration_sql=load_sql(__package__, "v91_sqlite_to_v92_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
