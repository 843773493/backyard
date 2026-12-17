"""压紧请求清单，保留原封存及 Fork 附件坐标。"""

import json
import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.storage.migrations.assembly.content_dag_through_v56 import (
    pack_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)


def compact_request_manifests(connection: sqlite3.Connection) -> None:
    for assembly_id, raw in connection.execute(
        "SELECT assembly_id,snapshot_json FROM context_assemblies ORDER BY rowid",
    ):
        manifest = json.loads(raw)
        if (canonical_json_bytes(manifest).decode("utf-8") != raw
                or manifest.pop("_storage_format", None) != "assembly_content_v1"
                or manifest["assembly_id"] != assembly_id):
            raise ValueError(f"source-mismatch: assembly 原清单身份或格式不一致: {assembly_id}")
        entries = {entry["plan_ordinal"]: entry["ref"] for entry in manifest["selection"]}
        locators = []
        for ordinal, identity, thread in connection.execute(
            "SELECT plan_ordinal,ref_id,ref_thread_id FROM context_assembly_selections "
            "WHERE assembly_id=? AND ref_type='canonical_item'", (assembly_id,),
        ):
            ref = entries.get(ordinal)
            if (ref is None or (ref["ref_type"], ref["ref_id"], ref["thread_id"])
                    != ("canonical_item", identity, thread)):
                raise ValueError(f"source-mismatch: assembly Item 坐标与清单不一致: {assembly_id}/{ordinal}")
            locators.append((ref["item_sequence"], assembly_id, ordinal))
        connection.executemany(
            "UPDATE context_assembly_selections SET ref_item_sequence=? WHERE assembly_id=? AND plan_ordinal=?",
            locators,
        )
        connection.execute(
            "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?",
            (pack_snapshot_manifest(manifest), assembly_id),
        )


def upgrade_rollout_v45(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=45)
        size = jsonl.stat().st_size
        if validate_commit_boundary(connection, size) != size:
            raise ValueError(f"请求清单升级要求先恢复未提交的 rollout 尾部: {jsonl}")
        migrate_schema_snapshot(
            connection, current_version=45, to_version=46, migration_name="v45_sqlite_to_v46_sqlite",
            migration_sql=load_sql(__package__, "v45_sqlite_to_v46_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        compact_request_manifests(connection)
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"请求清单升级候选完整性校验失败: {jsonl}")
