"""增加 Thread 引导的独立顺序，保护仍需要原投递语义的已登记输入。"""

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

ROLLOUT_V84_SOURCE_COMMIT = "916e6993a7ab57dc4b5aceb3e764d6f547b1f37f"
_ROLLOUT_V84_INSIDERS_1_0_11 = "8509a4c87068d103ad97cfc814edc5d48f7e5209"


def require_settled_legacy_thread_inputs(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    pending = connection.execute(
        "SELECT 'execution steer', operation_id FROM execution_steers WHERE status='pending' "
        "UNION ALL SELECT queue_dispatch_policy,COALESCE(composer_operation_id,job_id) "
        "FROM execution_queue WHERE phase<>'terminal' AND (queue_dispatch_policy<>'after_execution' "
        "OR json_extract(input_json,'$.interrupt_dependency') IS NOT NULL) "
        "UNION ALL SELECT queue_dispatch_policy,admission_idempotency_key FROM runtime_execution_wakeups "
        "WHERE state='pending' AND queue_dispatch_policy<>'after_execution' LIMIT 1",
    ).fetchone()
    if pending is not None:
        kind, identity = pending
        raise ValueError(f"旧 Thread 输入尚未结算，保留原件: {kind} {identity} ({jsonl})")


# backyard.migrations:rollout.schema:84:85
# backyard.plan:rollout-storage
# backyard.source:_ROLLOUT_V84_INSIDERS_1_0_11
# backyard.source:ROLLOUT_V84_SOURCE_COMMIT
def upgrade_rollout_v84(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=84)
        require_settled_legacy_thread_inputs(connection, jsonl=jsonl)
        migrate_schema_snapshot(
            connection, current_version=84, to_version=85, migration_name="v84_sqlite_to_v85_sqlite",
            migration_sql=load_sql(__package__, "v84_sqlite_to_v85_sqlite.sql"), jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
