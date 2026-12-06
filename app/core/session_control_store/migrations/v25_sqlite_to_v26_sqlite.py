"""保持通信预像及原回执不变，为定向发送及团队来源增加持久字段。"""

from __future__ import annotations

import sqlite3

from app.core.sqlite_state import _execute_migration_sql, load_sql


def add_collaboration_columns(connection: sqlite3.Connection) -> None:
    _execute_migration_sql(connection, load_sql(
        "app.core.session_control_communication_ledger", "migrations/v25_sqlite_to_v26_sqlite.sql",
    ))


def upgrade_control_v25(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 25:
            raise ValueError("通信协作升级只接受会话控制库 v25")
        add_collaboration_columns(connection)
        connection.execute("PRAGMA user_version=26")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("通信协作升级后外键校验失败")
