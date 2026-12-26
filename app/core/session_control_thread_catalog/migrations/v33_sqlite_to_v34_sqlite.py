"""只转换已登记来源在本次离线候选中生成的 v33 中间结构。"""

import sqlite3
from collections.abc import Mapping

from app.core.session_control_thread_catalog.activity import (
    ACTIVITY_COLUMNS,
    DirectoryActivity,
)
from app.core.sqlite_state import _execute_migration_sql, load_sql


def add_directory_columns(connection: sqlite3.Connection) -> None:
    _execute_migration_sql(connection, load_sql(
        "app.core.session_control_thread_catalog", "migrations/v33_sqlite_to_v34_sqlite.sql",
    ))


def initialize_directory(connection: sqlite3.Connection, states: Mapping[str, DirectoryActivity]) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 33:
            raise ValueError("目录初始化要求原控制库升级候选 v33")
        add_directory_columns(connection)
        connection.execute(
            "UPDATE thread_catalog SET directory_report_id=(SELECT execution_binding_id FROM thread_execution_intents "
            "WHERE thread_id=thread_catalog.thread_id) WHERE kind='child' AND deletion_revision IS NULL"
        )
        for thread_id, state in states.items():
            if connection.execute(
                f"UPDATE thread_catalog SET ({ACTIVITY_COLUMNS})=(?,?,?,?,?,?,?,?,?) "
                "WHERE thread_id=? AND deletion_revision IS NULL",
                (*state, thread_id),
            ).rowcount != 1:
                raise ValueError(f"目录初始化目标发生变化: {thread_id}")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Thread 目录候选完整性校验失败")
        connection.execute("PRAGMA user_version=34")
