"""从原 canonical Item 为独立工具输出建立精确定位索引。"""

import sqlite3
from itertools import chain
from pathlib import Path

from app.core.filesystem import native_io_path
from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.migrations.v4_jsonl_to_v5_jsonl import (
    read_v4_item,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.tool_output_store import HistoricalToolOutput


def upgrade_rollout_v82(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=82)
        migrate_schema_snapshot(
            connection, current_version=82, to_version=83, migration_name="v82_sqlite_to_v83_sqlite",
            migration_sql=load_sql(__package__, "v82_sqlite_to_v83_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        rows = connection.execute(
            "SELECT item_sequence,item_id,jsonl_offset,jsonl_length,content_hash,payload_length,source_revision "
            "FROM item_catalog WHERE semantic_kind='tool_result' ORDER BY item_sequence",
        )
        first = rows.fetchone()
        if first is None:
            return
        with native_io_path(jsonl).open("rb", buffering=0) as body:
            for sequence, item_id, offset, length, digest, payload_length, revision in chain((first,), rows):
                body.seek(offset)
                item = read_v4_item(
                    body.read(length), sequence=sequence, item_id=item_id, catalog_hash=digest,
                    payload_length=payload_length, source_revision=revision,
                )
                output = HistoricalToolOutput.from_payload(item.payload)
                if output is not None:
                    connection.execute(
                        "INSERT INTO item_tool_output_refs VALUES (?,?,?,?)",
                        (item_id, output.uri, output.byte_count, output.sha256),
                    )
