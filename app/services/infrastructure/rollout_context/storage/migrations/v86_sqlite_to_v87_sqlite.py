"""保留历史行号与已登记来源，将原文和 Fork 关联统一为 Item 坐标。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)

# TODO(1.0.23-insiders): 此固定来源退出支持时撤下独立 v86 准入，保留早期版本依赖的中间转换。
ROLLOUT_V86_SOURCE_COMMIT = "d35ea6a012424ce71014b0a1d14e5f67af5f8fe0"


def validate_rollout_v86(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    if not connection.execute(
        "SELECT 1 FROM database_meta WHERE singleton_id=1 AND schema_version=86 AND rollout_format_version=4 "
        "AND EXISTS(SELECT 1 FROM pragma_table_info('execution_queue') WHERE name='composer_root_assembly_id') "
        "AND EXISTS(SELECT 1 FROM pragma_table_info('item_catalog') WHERE name='content_hash' AND [notnull]=1) "
        "AND EXISTS(SELECT 1 FROM pragma_table_info('compaction_history_range_index') WHERE name='detached_hash')",
    ).fetchone():
        raise ValueError(f"Rollout v86 与已登记的历史结构不符，保留原件: {jsonl}")


# backyard.migrations:rollout.schema:86:87
# backyard.source:ROLLOUT_V86_SOURCE_COMMIT
# backyard.plan:rollout-storage
def upgrade_rollout_v86(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=86)
        migrate_schema_snapshot(
            connection, current_version=86, to_version=87, migration_name="v86_sqlite_to_v87_sqlite",
            migration_sql=load_sql(__package__, "v86_sqlite_to_v87_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
