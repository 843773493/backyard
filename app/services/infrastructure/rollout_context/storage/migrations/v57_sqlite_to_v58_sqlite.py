"""为结算后的资源激活保留可核验 header，释放冻结正文。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.activation.schema import (
    ACTIVATION_RETENTION_SCHEMA_SQL,
    read_resource_activation_schema_version,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)


def upgrade_rollout_v57(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if read_resource_activation_schema_version(connection) != 4:
            raise ValueError("rollout v57 缺少已识别的资源激活 v4，保留原件")
        migrate_schema_snapshot(
            connection, current_version=57, to_version=58, migration_name="v57_sqlite_to_v58_sqlite",
            migration_sql=ACTIVATION_RETENTION_SCHEMA_SQL,
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
