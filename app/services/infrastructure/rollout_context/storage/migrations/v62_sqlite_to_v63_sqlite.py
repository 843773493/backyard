"""把封存清单、精确请求和思考预览迁入原生压缩字节。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.assembly.content_store import (
    load_snapshot,
    pack_snapshot_manifest,
    restore_snapshot,
    snapshot_manifest,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    pack_projection_text,
    unpack_projection_text,
)
from app.services.infrastructure.rollout_context.storage.migrations.assembly import (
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


def upgrade_rollout_v62(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=62)
        timestamp = utc_now_text()
        migrate_schema_snapshot(
            connection, current_version=62, to_version=63, migration_name="v62_sqlite_to_v63_sqlite",
            migration_sql=load_sql(__package__, "v62_sqlite_to_v63_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=timestamp,
        )
        for assembly_id, session_id, thread_id, plan_hash, request_hash, retired, raw in connection.execute(
            "SELECT assembly_id,session_id,thread_id,plan_hash,request_hash,replay_retired_at,snapshot_json "
            "FROM context_assemblies ORDER BY rowid",
        ):
            legacy = content_pack_through_v62.read_snapshot_manifest(raw)
            if (tuple(legacy[key] for key in ("assembly_id", "session_id", "thread_id", "plan_hash", "request_hash"))
                    != (assembly_id, session_id, thread_id, plan_hash, request_hash)
                    or ("_replay" in legacy) != (retired is None)):
                raise ValueError(f"source-mismatch: 封存身份不一致: {assembly_id}")
            if retired is None:
                # 重新压缩真实封存，保持 canonical 请求和工具的原始内容。
                exact = restore_snapshot(connection, content_pack_through_v62.decode_replay(legacy))
                validate_v2_snapshot(exact)
                packed = pack_snapshot_manifest(snapshot_manifest(exact))
                if load_snapshot(connection, packed) != exact:
                    raise ValueError(f"source-mismatch: 封存升级改变了原请求: {assembly_id}")
            else:
                packed = pack_snapshot_manifest(legacy)
            connection.execute(
                "UPDATE context_assemblies SET snapshot_json=?,snapshot_selection_policy=?,snapshot_view_id=? "
                "WHERE assembly_id=?", (packed, legacy["selection_policy"], legacy["active_view_id"], assembly_id),
            )
        for item_id, reasoning, summary in connection.execute(
            "SELECT item_id,reasoning_text,summary_text FROM reasoning_blocks "
            "WHERE typeof(reasoning_text)='text' OR typeof(summary_text)='text'",
        ):
            connection.execute(
                "UPDATE reasoning_blocks SET reasoning_text=?,summary_text=? WHERE item_id=?",
                (
                    pack_projection_text(unpack_projection_text(reasoning)) if reasoning is not None else None,
                    pack_projection_text(unpack_projection_text(summary)) if summary is not None else None,
                    item_id,
                ),
            )
