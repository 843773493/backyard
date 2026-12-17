"""冻结视图块页复用历史前缀，保留原回退边界。"""

import json
import sqlite3
from hashlib import sha256
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v76(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=76)
        migrate_schema_snapshot(
            connection, current_version=76, to_version=77, migration_name="v76_sqlite_to_v77_sqlite",
            migration_sql=load_sql(__package__, "v76_sqlite_to_v77_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        connection.executemany(
            "UPDATE context_block_pages SET content_key=? WHERE page_id=?",
            ((sha256(canonical_json_bytes(json.loads(encoded))).digest(), page_id)
             for page_id, encoded in connection.execute("SELECT page_id,content_key FROM context_block_pages ORDER BY page_id")),
        )
