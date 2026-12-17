"""回收重复的推理与工具正文，精简历史模型显示投影。"""

import json
import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.identity.model_source import MODEL_SOURCE_EXTENSION
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    catalog_projection_manifest,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    download_confirmation_preview,
    unpack_projection_text,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v61(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=61)
        connection.execute(
            "UPDATE item_projections SET content='',content_length=0,content_truncated=0,is_refusal=0 "
            "WHERE item_sequence IN (SELECT item_sequence FROM item_catalog WHERE semantic_kind='reasoning')",
        )
        for sequence, content, truncated in connection.execute(
            "SELECT p.item_sequence,p.content,p.content_truncated FROM item_catalog i "
            "JOIN item_projections p USING(item_sequence) WHERE i.semantic_kind='tool_result' ORDER BY i.item_sequence",
        ):
            if truncated or not download_confirmation_preview(unpack_projection_text(content)):
                connection.execute(
                    "UPDATE item_projections SET content='',content_length=0,content_truncated=0,is_refusal=0 "
                    "WHERE item_sequence=?", (sequence,),
                )
        for sequence, manifest in connection.execute(
            "SELECT item_sequence,projection_manifest_json FROM item_catalog WHERE "
            "json_type(projection_manifest_json, ?) IS NOT NULL ORDER BY item_sequence",
            (f'$.extensions."{MODEL_SOURCE_EXTENSION}"',),
        ):
            connection.execute(
                "UPDATE item_catalog SET projection_manifest_json=? WHERE item_sequence=?",
                (catalog_projection_manifest(json.loads(manifest)), sequence),
            )
        timestamp = utc_now_text()
        migrate_schema_snapshot(
            connection, current_version=61, to_version=62, migration_name="v61_sqlite_to_v62_sqlite",
            migration_sql="", jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=timestamp,
        )
