"""以本库稳定整数键关联封存明细，保留外部请求身份。"""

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


def upgrade_rollout_v63(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=63)
        timestamp = utc_now_text()
        migrate_schema_snapshot(
            connection, current_version=63, to_version=64, migration_name="v63_sqlite_to_v64_sqlite",
            migration_sql=load_sql(__package__, "v63_sqlite_to_v64_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=timestamp,
        )
