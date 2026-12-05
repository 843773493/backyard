"""离线为 v37 rollout 补建输入用量索引，保留原事实格式。"""

import sqlite3
from pathlib import Path

from app.services.infrastructure.rollout_context.storage.schema import (
    REPORTED_INPUT_INDEX_SQL,
)
from app.services.infrastructure.rollout_context.storage.schema_upgrade import (
    execute_atomic_schema_sql,
    validate_schema_journal,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)


def needs_request_budget_index(
    connection: sqlite3.Connection, jsonl: Path, *, session_id: str, thread_id: str,
) -> bool:
    owner = connection.execute(
        "SELECT session_id,thread_id,schema_version,rollout_format_version,database_state "
        "FROM database_meta WHERE singleton_id=1"
    ).fetchone()
    if owner is not None and owner[2] in (38, 39) and tuple(owner) == (session_id, thread_id, owner[2], 4, "active"):
        return False
    if owner is None or tuple(owner) != (session_id, thread_id, 37, 4, "active"):
        raise ValueError(f"预算索引维护要求已提交的原 Thread rollout v37/v4，保留原件: {jsonl}")
    if connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='item_catalog_reported_input_index'"
    ).fetchone() is not None:
        return False
    validate_schema_journal(connection, 37)
    size = jsonl.stat().st_size
    if validate_commit_boundary(connection, size) != size:
        raise ValueError(f"预算索引维护要求先恢复未提交的 rollout 尾部: {jsonl}")
    return True


def upgrade_request_budget_index(
    connection: sqlite3.Connection, jsonl: Path, *, session_id: str, thread_id: str,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if needs_request_budget_index(connection, jsonl, session_id=session_id, thread_id=thread_id):
            execute_atomic_schema_sql(connection, REPORTED_INPUT_INDEX_SQL)
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError(f"预算索引候选完整性校验失败: {jsonl}")
