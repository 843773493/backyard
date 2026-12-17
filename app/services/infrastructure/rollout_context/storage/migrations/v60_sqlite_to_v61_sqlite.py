"""移除已退役检查点的重复 header 与运行诊断，保留历史坐标和 Delta 依赖。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    RETIRED_CHECKPOINT_ENVELOPE_FIELDS,
)


def upgrade_rollout_v60(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=60)
        timestamp = utc_now_text()
        migrate_schema_snapshot(
            connection, current_version=60, to_version=61, migration_name="v60_sqlite_to_v61_sqlite",
            migration_sql=f"UPDATE checkpoints SET {RETIRED_CHECKPOINT_ENVELOPE_FIELDS} WHERE runtime_retired=1",
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=timestamp,
        )
