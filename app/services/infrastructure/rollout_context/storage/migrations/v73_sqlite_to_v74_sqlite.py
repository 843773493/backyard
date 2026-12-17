"""用原 view 父边生成紧凑祖先坐标。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    store_view_lineage,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v73(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=73)
        migrate_schema_snapshot(
            connection, current_version=73, to_version=74, migration_name="v73_sqlite_to_v74_sqlite",
            migration_sql=load_sql(__package__, "v73_sqlite_to_v74_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        for (view_id,) in connection.execute(
            "SELECT view_id FROM context_views WHERE parent_view_id IS NOT NULL ORDER BY creation_sequence",
        ):
            store_view_lineage(connection, view_id)
