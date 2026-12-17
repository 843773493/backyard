"""为已登记的 v27 会话控制库增加普通 child 标题。"""

import sqlite3

from app.core.sqlite_state import _execute_migration_sql, load_sql


def upgrade_control_v27(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 27:
            raise ValueError("会话命名升级只接受会话控制库 v27")
        _execute_migration_sql(connection, load_sql(
            "app.core.session_control_store", "migrations/v27_sqlite_to_v28_sqlite.sql",
        ))
        connection.execute(load_sql(
            "app.core.session_control_thread_catalog", "migrations/thread_catalog_revision_title.sql",
        ))
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError("会话命名候选控制库完整性校验失败")
        connection.execute("PRAGMA user_version=28")
