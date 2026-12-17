"""将已授权 dev 的 Session 共同选择写入其已发布主 Thread。"""

import sqlite3
from pathlib import Path

from app.core.session_control_store.thread_creation_record import (
    _IDX_THREAD_CREATION_DELEGATION_DDL,
)
from app.core.session_control_thread_catalog.thread_catalog import (
    THREAD_CATALOG_TABLE_DDL,
)
from app.core.sqlite_state import load_sql

_THREAD_COLUMNS = "thread_id, kind, created_at, graph_id, graph_revision, graph_schema_hash, capability_profile_hash"


def upgrade_control_v22(
    connection: sqlite3.Connection, *, path: Path, main_thread_id: str, agent_id: str, model_plan_id: str,
) -> None:
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 22:
            raise ValueError(f"Thread 选择转换只接受 control v22: {path}")
        threads = [tuple(row) for row in connection.execute("SELECT thread_id, kind FROM thread_catalog")]
        if threads != [(main_thread_id, "main")] or connection.execute(
            "SELECT 1 FROM thread_creation_records LIMIT 1"
        ).fetchone():
            raise ValueError(f"dev 来源不再是已核验的主 Thread 格式，保留原库: {path}")
        connection.execute(THREAD_CATALOG_TABLE_DDL.replace("thread_catalog (", "thread_catalog_v23 (", 1))
        connection.execute(
            f"INSERT INTO thread_catalog_v23 ({_THREAD_COLUMNS}, agent_id, model_plan_id) "
            f"SELECT {_THREAD_COLUMNS}, ?, ? FROM thread_catalog",
            (agent_id, model_plan_id),
        )
        connection.execute("DROP TABLE thread_catalog")
        connection.execute("ALTER TABLE thread_catalog_v23 RENAME TO thread_catalog")
        connection.execute("DROP TABLE thread_creation_records")
        connection.execute(load_sql("app.core.session_control_store", "migrations/thread_creation_records_v27.sql"))
        connection.execute(_IDX_THREAD_CREATION_DELEGATION_DDL)
        connection.execute("PRAGMA user_version=23")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok" or connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchone():
            raise ValueError(f"dev 会话控制库候选完整性校验失败: {path}")
