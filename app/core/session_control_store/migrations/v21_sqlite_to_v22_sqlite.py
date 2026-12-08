"""标记经确认不含旧冻结输入的 dev 会话控制库。"""

import sqlite3


def upgrade_control_v21(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 21:
            raise ValueError("模型方案转换只接受 control v21")
        # v22 的物理表与 v21 相同。实际来源没有需要重解释的内部受理或派生任务。
        for table in ("thread_execution_intents", "background_tasks", "communication_inbox", "communication_outbox"):
            if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValueError(f"dev control 包含未覆盖的旧输入: {table}")
        connection.execute("PRAGMA user_version=22")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok" or connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("dev 会话控制候选完整性校验失败")
