"""停写后收敛 Item 默认版本和封存回执的重复字段。"""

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


def upgrade_rollout_v71(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=71)
        if connection.execute(
            "SELECT 1 FROM context_assemblies assembly JOIN storage_commits receipt "
            "ON receipt.commit_kind='assembly_sealed' AND receipt.subject_id=assembly.assembly_id "
            "WHERE json_type(receipt.metadata_json,'$.provider_preflight_tail') IS NOT NULL "
            "AND (json_extract(receipt.metadata_json,'$.session_id'),json_extract(receipt.metadata_json,'$.thread_id'),"
            "json_extract(receipt.metadata_json,'$.assembly_id'),json_extract(receipt.metadata_json,'$.plan_hash'),"
            "json_extract(receipt.metadata_json,'$.request_hash')) IS NOT "
            "(assembly.session_id,assembly.thread_id,assembly.assembly_id,assembly.plan_hash,assembly.request_hash) "
            "LIMIT 1",
        ).fetchone() is not None:
            raise ValueError(f"封存回执归属不一致，保留原件: {jsonl}")
        migrate_schema_snapshot(
            connection, current_version=71, to_version=72, migration_name="v71_sqlite_to_v72_sqlite",
            migration_sql=load_sql(__package__, "v71_sqlite_to_v72_sqlite.sql")
            + load_sql(__package__, "catalog/runtime_state_locator_index.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
