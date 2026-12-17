"""保留历史成员坐标，以 canonical Item 序号重建成员块索引。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)


def upgrade_rollout_v53(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        migrate_schema_snapshot(
            connection, current_version=53, to_version=54, migration_name="v53_sqlite_to_v54_sqlite",
            migration_sql=load_sql(__package__, "v53_sqlite_to_v54_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
