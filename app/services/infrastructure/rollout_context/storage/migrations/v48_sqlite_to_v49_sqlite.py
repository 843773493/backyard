"""压实既有草稿清单，原 JCS 字节与封存摘要不变。"""

import sqlite3
from pathlib import Path
from zlib import compress

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import _execute_migration_sql, load_sql, utc_now_text
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)


def compact_plan_manifests(connection: sqlite3.Connection) -> None:
    for session_id, thread_id, plan_id, initial, draft in connection.execute(
        "SELECT session_id,thread_id,plan_id,creation_json,draft_json FROM context_plans",
    ):
        connection.execute(
            "UPDATE context_plans SET creation_manifest=?,draft_manifest=? "
            "WHERE session_id=? AND thread_id=? AND plan_id=?",
            (compress(initial.encode(), level=1) if initial else b"",
             compress(draft.encode(), level=1) if draft else b"", session_id, thread_id, plan_id),
        )


def upgrade_rollout_v48(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    ddl = load_sql(__package__, "v48_sqlite_to_v49_sqlite.sql")
    add_manifests, _, drop_text = ddl.partition("-- retire-legacy-columns")
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=48)
        size = jsonl.stat().st_size
        if validate_commit_boundary(connection, size) != size:
            raise ValueError(f"草稿清单升级要求先恢复未提交的 rollout 尾部: {jsonl}")
        _execute_migration_sql(connection, add_manifests)
        compact_plan_manifests(connection)
        migrate_schema_snapshot(
            connection, current_version=48, to_version=49, migration_name="v48_sqlite_to_v49_sqlite",
            migration_sql=drop_text,
            jsonl_path=jsonl, transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError(f"草稿清单升级候选完整性校验失败: {jsonl}")
