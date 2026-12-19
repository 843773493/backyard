"""把已登记的 v3 Detail 正文字节导入同一 rollout SQLite。"""

import sqlite3
from pathlib import Path

from app.core.filesystem import native_io_path
from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.assembly.detail_registry import (
    _COLUMNS,
    _detail_record,
)
from app.services.infrastructure.rollout_context.runtime.detail_payload import (
    parse_detail_payload,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v83(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=83)
        migrate_schema_snapshot(
            connection, current_version=83, to_version=84, migration_name="v83_sqlite_to_v84_sqlite",
            migration_sql=load_sql(__package__, "v83_sqlite_to_v84_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        rows = connection.execute(
            f"SELECT {','.join(_COLUMNS)} FROM context_plan_details WHERE availability='available' ORDER BY detail_ref",
        )
        root = native_io_path(jsonl.parent)
        for row in rows:
            record = _detail_record(tuple(row))
            payload_path = root / Path(record.relative_path).relative_to("rollout")
            if any(path.is_symlink() for path in (root, payload_path.parent.parent, payload_path.parent, payload_path)):
                raise ValueError(f"detail-unavailable: 旧正文路径经过符号链接: {record.detail_ref}")
            raw = payload_path.read_bytes()
            _, parsed = parse_detail_payload(raw, detail_ref=record.detail_ref)
            if parsed != record:
                raise ValueError(f"detail-unavailable: 旧正文与登记记录不一致: {record.detail_ref}")
            connection.execute("UPDATE context_plan_details SET payload=? WHERE detail_ref=?", (raw, row[0]))
