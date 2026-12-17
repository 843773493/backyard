"""释放已退役封存的来源正文，保留历史采用证据。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.migrations.assembly.content_dag_through_v56 import (
    read_snapshot_manifest,
    strip_retired_request_sources,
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


def upgrade_rollout_v50(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=50)
        size = jsonl.stat().st_size
        if validate_commit_boundary(connection, size) != size:
            raise ValueError(f"来源正文升级要求先恢复未提交的 rollout 尾部: {jsonl}")
        migrate_schema_snapshot(
            connection, current_version=50, to_version=51, migration_name="v50_sqlite_to_v51_sqlite",
            migration_sql=load_sql(__package__, "v50_sqlite_to_v51_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        for assembly_id, raw in connection.execute(
            "SELECT assembly_id,snapshot_json FROM context_assemblies WHERE replay_retired_at IS NOT NULL",
        ):
            manifest = read_snapshot_manifest(raw)
            if manifest["assembly_id"] != assembly_id or "retired_definition_frames" not in manifest:
                raise ValueError("source-mismatch: 已退役封存身份不一致")
            retired = strip_retired_request_sources(connection, manifest)
            connection.execute(
                "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?", (retired, assembly_id),
            )
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"来源正文升级候选完整性校验失败: {jsonl}")
