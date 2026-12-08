"""离线转换已核验且没有旧团队任务的 dev 会话控制库。"""

import sqlite3

from app.core.sqlite_state import load_sql


def upgrade_control_v23(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if tuple(connection.execute("PRAGMA user_version").fetchone()) != (23,):
            raise ValueError("任务 Turn 转换只接受控制库 v23")
        for table in (
            "collaboration_boards", "collaboration_members", "collaboration_fanouts",
            "thread_execution_intents", "background_tasks", "communication_inbox", "communication_outbox",
        ):
            if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValueError(f"dev 控制库含未登记的旧任务来源: {table}")
        connection.execute(load_sql("app.core.session_control_store", "migrations/collaboration_team_memberships.sql"))
        connection.execute("PRAGMA user_version=24")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok" or connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("控制库候选完整性校验失败")
