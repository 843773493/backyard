"""消除压缩原文索引中已有 canonical locator 的重复身份。"""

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


def upgrade_rollout_v74(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=74)
        if connection.execute(
            "SELECT 1 FROM compaction_history_ranges history JOIN item_catalog item USING(item_id) "
            "WHERE history.source_revision IS NOT item.source_revision "
            "OR history.content_hash IS NOT item.content_hash LIMIT 1",
        ).fetchone() is not None:
            raise ValueError(f"source-mismatch: 压缩原文范围与 canonical Item 版本不一致: {jsonl}")
        migrate_schema_snapshot(
            connection, current_version=74, to_version=75, migration_name="v74_sqlite_to_v75_sqlite",
            migration_sql=load_sql(__package__, "v74_sqlite_to_v75_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
