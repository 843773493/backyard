"""只转换原升级计划中的未发布候选；SQLite 与 JSONL 由调用方成套发布。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.migrations.v4_jsonl_to_v5_jsonl import (
    convert_canonical_v4,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ensure_query_indexes,
)


# backyard.migrations:rollout.schema:87:88
# backyard.plan:rollout-storage
def upgrade_rollout_v87(connection: sqlite3.Connection, *, jsonl: Path, destination: Path) -> None:
    from app.services.infrastructure.rollout_context.storage.migrations.assembly.v2_json_to_v3_json import (
        migrate_assembly_manifests,
    )
    from app.services.infrastructure.rollout_context.storage.migrations.checkpoint.v1_msgpack_to_v2_msgpack import (
        migrate_pending_message_references,
    )

    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=87)
        convert_canonical_v4(connection, jsonl, destination)
        migrate_assembly_manifests(connection)
        migrate_pending_message_references(connection)
        migrate_schema_snapshot(
            connection, current_version=87, to_version=88, migration_name="v87_sqlite_to_v88_sqlite",
            migration_sql=load_sql(__package__, "v87_sqlite_to_v88_sqlite.sql"), jsonl_path=destination,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        ensure_query_indexes(connection)
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"rollout v88 候选完整性校验失败，保留原件: {jsonl}")
