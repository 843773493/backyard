"""移除重复的草稿贡献与工具正文索引。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)


def upgrade_rollout_v55(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        migrate_schema_snapshot(
            connection, current_version=55, to_version=56, migration_name="v55_sqlite_to_v56_sqlite",
            migration_sql=load_sql(__package__, "v55_sqlite_to_v56_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
