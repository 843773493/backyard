"""用户授权的 dev 控制库 v20→v21；仅转换停写候选，不进入普通读取。"""

from __future__ import annotations

import sqlite3

from app.core.session_control_communication_ledger.communication_ledger import (
    COMMUNICATION_INBOX_TABLE_DDL,
    COMMUNICATION_OUTBOX_TABLE_DDL,
    IDX_COMMUNICATION_INBOX_TARGET_ACCEPTED_DDL,
)


def validate_control_v20(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA user_version").fetchone()[0] != 20:
        raise ValueError("会话控制转换只接受 v20，保留原件")
    # TODO：仅支持本次用户授权、通信账本为空的 dev 来源；退出该来源后删除。
    # 活跃通信涉及冻结的请求语义，不能只重命名字段或猜测投递策略。
    for table in ("communication_outbox", "communication_inbox"):
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if "delivery_policy" not in columns or "queue_dispatch_policy" in columns:
            raise ValueError(f"v20 通信表结构不匹配: {table}")
        if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError(f"v20 通信账本非空，须由原运行时先结算: {table}")


def upgrade_control_v20(connection: sqlite3.Connection) -> None:
    validate_control_v20(connection)
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        for table, ddl in (("communication_outbox", COMMUNICATION_OUTBOX_TABLE_DDL),
                           ("communication_inbox", COMMUNICATION_INBOX_TABLE_DDL)):
            connection.execute(f"DROP TABLE {table}")
            connection.execute(ddl)
        connection.execute(IDX_COMMUNICATION_INBOX_TARGET_ACCEPTED_DDL)
        connection.execute("PRAGMA user_version=21")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("会话控制转换后外键校验失败")
