"""在现有队列行登记开轮输入的首次封存引用。"""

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

ROLLOUT_V85_SOURCE_COMMIT = "05c4aac02411c9da636d6274b76e9c64229782e4"
_ROLLOUT_V85_INSIDERS_1_0_15 = "fe37eee76c91847e8b9d9c790c6daa286c3bae9d"


# backyard.migrations:rollout.schema:85:86
# backyard.plan:rollout-storage
# backyard.source:ROLLOUT_V85_SOURCE_COMMIT
# backyard.source:_ROLLOUT_V85_INSIDERS_1_0_15
def upgrade_rollout_v85(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=85)
        migrate_schema_snapshot(
            connection, current_version=85, to_version=86, migration_name="v85_sqlite_to_v86_sqlite",
            migration_sql=load_sql(__package__, "v85_sqlite_to_v86_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
