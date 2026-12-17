"""扩大 Thread 创建用途约束，不改变旧创建记录或初始执行意图。"""

import sqlite3

from app.core.session_control_store.thread_creation_record import (
    _IDX_THREAD_CREATION_DELEGATION_DDL,
)
from app.core.sqlite_state import _execute_migration_sql, load_sql


def upgrade_control_v26(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 26:
            raise ValueError("工作区复制升级仅接受会话控制库 v26")
        connection.execute("ALTER TABLE thread_creation_records RENAME TO thread_creation_records_v26")
        connection.execute(load_sql("app.core.session_control_store", "migrations/thread_creation_records_v27.sql"))
        _execute_migration_sql(connection, load_sql(
            "app.core.session_control_store", "migrations/v26_sqlite_to_v27_sqlite.sql",
        ))
        connection.execute("DROP TABLE thread_creation_records_v26")
        connection.execute(_IDX_THREAD_CREATION_DELEGATION_DDL)
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or connection.execute(
            "PRAGMA foreign_key_check",
        ).fetchone():
            raise ValueError("工作区复制升级的控制库候选完整性校验失败")
        connection.execute("PRAGMA user_version=27")
