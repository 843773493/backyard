"""把封存内容 DAG 转换为独立可恢复的请求与历史清单。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.assembly.content_store import (
    restore_snapshot,
    snapshot_manifest,
)
from app.services.infrastructure.rollout_context.storage.migrations.assembly import (
    content_pack_through_v58,
    content_pack_through_v62,
)
from app.services.infrastructure.rollout_context.storage.migrations.assembly.content_dag_through_v56 import (
    expand_retired_snapshot,
    expand_snapshot_content,
    read_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.storage.migrations.assembly.v2_json_to_v3_json import (
    validate_v2_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v56(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=56)
        for assembly_id, session, thread, plan_hash, request_hash, raw, retired in connection.execute(
            "SELECT assembly_id,session_id,thread_id,plan_hash,request_hash,snapshot_json,replay_retired_at "
            "FROM context_assemblies ORDER BY rowid",
        ):
            manifest = read_snapshot_manifest(raw)
            if tuple(manifest[field] for field in ("assembly_id", "session_id", "thread_id", "plan_hash", "request_hash")) != (
                assembly_id, session, thread, plan_hash, request_hash,
            ) or ("retired_definition_frames" in manifest) != (retired is not None):
                raise ValueError(f"source-mismatch: 封存身份不一致: {assembly_id}")
            if retired is None:
                snapshot = expand_snapshot_content(connection, manifest, jsonl=jsonl)
                validate_v2_snapshot(snapshot)
                packed = content_pack_through_v58.pack_snapshot_manifest(
                    content_pack_through_v62.encode_replay(snapshot_manifest(snapshot)),
                )
                roundtrip = content_pack_through_v62.decode_replay(content_pack_through_v58.read_snapshot_manifest(packed))
                if restore_snapshot(connection, roundtrip) != snapshot:
                    raise ValueError(f"source-mismatch: 转换改变了原请求: {assembly_id}")
            else:
                packed = content_pack_through_v58.pack_snapshot_manifest(
                    expand_retired_snapshot(connection, manifest, jsonl=jsonl),
                )
            connection.execute("UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?", (packed, assembly_id))
        migrate_schema_snapshot(
            connection, current_version=56, to_version=57, migration_name="v56_sqlite_to_v57_sqlite",
            migration_sql=load_sql(__package__, "v56_sqlite_to_v57_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
