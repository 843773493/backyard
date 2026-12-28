"""停写后精简控制事件与压缩原文定位。"""

import json
import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.domain.itemized.serde.registry import parse_frozen_context_ref
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v68(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=68)
        for item_id, revision, raw, stored_hash in connection.execute(
            "SELECT history.item_id,history.source_revision,history.ref_json,item.content_hash "
            "FROM compaction_history_ranges history LEFT JOIN item_catalog item "
            "USING(item_id,source_revision)",
        ):
            value = json.loads(raw)
            source = parse_frozen_context_ref(value)
            if (source.ref_type != "canonical_item" or (source.ref_id, value["source_revision"]) != (item_id, revision)
                    or not source.session_id or not source.thread_id or not value["content_hash"]
                    or (stored_hash is not None and value["content_hash"] != stored_hash)):
                raise ValueError(f"source-mismatch: 压缩原文来源与已冻结范围不一致: {item_id}")
        migrate_schema_snapshot(
            connection, current_version=68, to_version=69, migration_name="v68_sqlite_to_v69_sqlite",
            migration_sql=load_sql(__package__, "v68_sqlite_to_v69_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
