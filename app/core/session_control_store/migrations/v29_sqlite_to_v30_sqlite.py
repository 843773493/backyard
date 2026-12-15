"""沿会话控制库增加精确子 Thread 的删除提交与收尾回执。"""

import sqlite3

from app.core.sqlite_state import _execute_migration_sql, load_sql

THREAD_DELETE_SCHEMA = load_sql(
    "app.core.session_control_thread_catalog", "migrations/v29_sqlite_to_v30_sqlite.sql",
)


def upgrade_control_v29(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 29:
            raise ValueError("子 Thread 删除升级只接受会话控制库 v29")
        _execute_migration_sql(connection, THREAD_DELETE_SCHEMA)
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError("子 Thread 删除候选控制库完整性校验失败")
        connection.execute("PRAGMA user_version=30")
