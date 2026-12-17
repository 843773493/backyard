"""将有界 Item 预览迁到 canonical Item 的整数键，压缩较长预览。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    pack_projection_text,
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


def upgrade_rollout_v51(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=51)
        size = jsonl.stat().st_size
        if validate_commit_boundary(connection, size) != size:
            raise ValueError(f"历史预览升级要求先恢复未提交的 rollout 尾部: {jsonl}")
        conflict = connection.execute(
            "SELECT p.item_id FROM item_projections p LEFT JOIN item_catalog item USING(item_sequence) "
            "WHERE p.item_id IS NOT item.item_id OR p.id IS NOT item.item_id "
            "OR p.semantic_kind IS NOT item.semantic_kind OR p.payload_kind IS NOT item.payload_kind "
            "OR p.status IS NOT item.status OR p.turn_id IS NOT item.turn_id OR p.turn_scope IS NOT item.turn_scope "
            "OR p.message_group_id IS NOT item.message_group_id OR p.wire_role IS NOT item.wire_role "
            "OR p.created_at IS NOT item.created_at OR p.content_hash IS NOT item.content_hash "
            "OR p.has_reasoning IS NOT (item.semantic_kind='reasoning') "
            "OR p.has_tool_calls IS NOT (item.semantic_kind='tool_call') OR p.projection_version<>1 LIMIT 1",
        ).fetchone()
        if conflict is not None:
            raise ValueError(f"历史预览与 canonical Item 不一致: {conflict[0]}")
        migrate_schema_snapshot(
            connection, current_version=51, to_version=52, migration_name="v51_sqlite_to_v52_sqlite",
            migration_sql=load_sql(__package__, "v51_sqlite_to_v52_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        for sequence, content in connection.execute(
            "SELECT item_sequence,content FROM item_projections WHERE length(content)>=32 ORDER BY item_sequence",
        ):
            packed = pack_projection_text(content)
            if isinstance(packed, bytes):
                connection.execute(
                    "UPDATE item_projections SET content=? WHERE item_sequence=?", (packed, sequence),
                )
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"历史预览升级候选完整性校验失败: {jsonl}")
