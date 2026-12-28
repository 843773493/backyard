"""把与 SQL 定位无关的封存清单字段合并压缩，保持原精确请求。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.assembly.content_store import (
    restore_snapshot,
)
from app.services.infrastructure.rollout_context.storage.migrations.assembly import (
    content_pack_through_v58,
    content_pack_through_v62,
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


def upgrade_rollout_v58(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=58)
        for assembly, session, thread, plan_hash, request_hash, retired, raw in connection.execute(
            "SELECT assembly_id,session_id,thread_id,plan_hash,request_hash,replay_retired_at,snapshot_json "
            "FROM context_assemblies ORDER BY rowid",
        ):
            manifest = content_pack_through_v58.read_snapshot_manifest(raw)
            fields = ("assembly_id", "session_id", "thread_id", "plan_hash", "request_hash")
            if tuple(manifest[field] for field in fields) != (assembly, session, thread, plan_hash, request_hash):
                raise ValueError(f"source-mismatch: 封存身份不一致: {assembly}")
            if ("_replay" in manifest) != (retired is None):
                raise ValueError(f"source-mismatch: 封存保留状态不一致: {assembly}")
            if retired is None:
                validate_v2_snapshot(restore_snapshot(connection, content_pack_through_v62.decode_replay(manifest)))
            packed = content_pack_through_v62.pack_snapshot_manifest(manifest)
            if content_pack_through_v62.read_snapshot_manifest(packed) != manifest:
                raise ValueError(f"source-mismatch: 封存清单升级改变了原内容: {assembly}")
            connection.execute("UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?", (packed, assembly))
        timestamp = utc_now_text()
        migrate_schema_snapshot(
            connection, current_version=58, to_version=59, migration_name="v58_sqlite_to_v59_sqlite",
            migration_sql="", jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=timestamp,
        )
