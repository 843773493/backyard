"""为已登记的 v28 会话控制库增加 Thread 级思考强度选择。"""

import sqlite3

from app.core.session_control_store.migrations.v27_sqlite_to_v28_sqlite import (
    upgrade_control_v27,
)
from app.core.sqlite_state import _execute_migration_sql, load_sql


def upgrade_control_v28(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 28:
            raise ValueError("Thread 思考强度升级只接受会话控制库 v28")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(thread_catalog)")}
        if "reasoning_effort" in columns:
            connection.execute("PRAGMA user_version=29")
            return
        _execute_migration_sql(connection, load_sql(
            "app.core.session_control_store", "migrations/v28_sqlite_to_v29_sqlite.sql",
        ))
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError("Thread 思考强度候选控制库完整性校验失败")
        connection.execute("PRAGMA user_version=29")


def upgrade_control_to_v29(connection: sqlite3.Connection) -> None:
    """把已交付的 v27/v28 控制库升到 v29；应用时按实际版本决定链路。"""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == 29:
        return
    if version == 27:
        upgrade_control_v27(connection)
        version = 28
    if version != 28:
        raise ValueError(f"Thread 思考强度升级不支持会话控制库 v{version}")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(thread_catalog)")}
    if "reasoning_effort" in columns:
        connection.execute("PRAGMA user_version=29")
        return
    upgrade_control_v28(connection)
