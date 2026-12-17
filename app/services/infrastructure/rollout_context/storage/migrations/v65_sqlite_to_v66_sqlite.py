"""在既有派发记录中补入冻结历史标记所需的投影。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    freeze_context_notice_projection,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v65(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=65)
        migrate_schema_snapshot(
            connection, current_version=65, to_version=66, migration_name="v65_sqlite_to_v66_sqlite",
            migration_sql=load_sql(__package__, "v65_sqlite_to_v66_sqlite.sql"),
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        # 用请求封存时的 view 重建，不能以升级时的当前 view 重写旧分支标记。
        calls = connection.execute(
            "SELECT call.model_call_id, assembly.snapshot_view_id FROM model_calls call "
            "JOIN context_assemblies assembly ON assembly.assembly_id=call.assembly_id "
            "WHERE call.dispatch_state IN ('dispatched','completed','failed') ORDER BY call.rowid",
        )
        for model_call_id, view_id in calls:
            freeze_context_notice_projection(connection, model_call_id, view_id)
