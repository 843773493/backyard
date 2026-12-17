"""登记运行态退役标记，回收沿运行时原 owner 执行。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)


def upgrade_rollout_v52(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        migrate_schema_snapshot(
            connection, current_version=52, to_version=53, migration_name="v52_sqlite_to_v53_sqlite",
            migration_sql=load_sql(__package__, "v52_sqlite_to_v53_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
