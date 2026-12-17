"""停写后将 canonical 关系索引改为 Item 整数坐标。"""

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


def upgrade_rollout_v72(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=72)
        if connection.execute(
            "SELECT 1 FROM item_relations WHERE canonical_item_id IS NOT NULL AND ("
            "source_ref IS NOT canonical_item_id OR "
            "relation_id IS NOT 'canonical-relation:'||canonical_item_id||':'||canonical_relation_ordinal "
            "OR attempt IS NOT NULL OR supersedes_relation_id IS NOT NULL OR replay_input<>0) LIMIT 1",
        ).fetchone() is not None:
            raise ValueError(f"canonical 关系包含不一致的重复身份，保留原件: {jsonl}")
        migrate_schema_snapshot(
            connection, current_version=72, to_version=73, migration_name="v72_sqlite_to_v73_sqlite",
            migration_sql=load_sql(__package__, "v72_sqlite_to_v73_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
