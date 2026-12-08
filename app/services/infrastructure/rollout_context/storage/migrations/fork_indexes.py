"""为已授权的 rollout v37 补齐 Fork 定位结构，保留既有事实格式。"""

import sqlite3
from pathlib import Path

from app.services.infrastructure.rollout_context.storage.schema import (
    ensure_fork_indexes,
    has_fork_indexes,
)
from app.services.infrastructure.rollout_context.storage.schema_upgrade import (
    validate_schema_journal,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)


def needs_fork_indexes(
    connection: sqlite3.Connection, jsonl: Path, *, session_id: str, thread_id: str,
) -> bool:
    owner = connection.execute(
        "SELECT session_id,thread_id,schema_version,rollout_format_version,database_state "
        "FROM database_meta WHERE singleton_id=1"
    ).fetchone()
    if owner is not None and owner[2] in (38, 39) and tuple(owner) == (session_id, thread_id, owner[2], 4, "active"):
        return False
    if owner is None or tuple(owner) != (session_id, thread_id, 37, 4, "active"):
        raise ValueError(f"Fork 索引维护要求已提交的原 Thread rollout v37，保留原件: {jsonl}")
    if has_fork_indexes(connection):
        return False
    validate_schema_journal(connection, 37)
    validate_commit_boundary(connection, jsonl.stat().st_size)
    return True


def upgrade_fork_indexes(
    connection: sqlite3.Connection, jsonl: Path, *, session_id: str, thread_id: str,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if needs_fork_indexes(connection, jsonl, session_id=session_id, thread_id=thread_id):
            ensure_fork_indexes(connection)
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError(f"Fork 索引候选完整性校验失败: {jsonl}")
