"""为候选控制库增加 Thread 归档和初始执行取消状态。"""

import sqlite3

from app.core.session_control_store.execution_intent import (
    _IDX_THREAD_EXECUTION_INTENT_STATE_DDL,
    _IDX_THREAD_EXECUTION_INTENT_THREAD_DDL,
    _THREAD_EXECUTION_INTENTS_TABLE_DDL,
)
from app.core.session_control_thread_catalog.thread_catalog import THREAD_ARCHIVE_DDLS


def upgrade_control_v24(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != 24:
            raise ValueError("归档升级只接受会话控制库 v24")
        for ddl in THREAD_ARCHIVE_DDLS:
            connection.execute(ddl)
        connection.execute("ALTER TABLE thread_execution_intents RENAME TO thread_execution_intents_v24")
        connection.execute(_THREAD_EXECUTION_INTENTS_TABLE_DDL)
        # v25 只扩展状态约束，沿旧列名保留所有已有派发记录。
        columns = (
            "admission_idempotency_key, session_id, thread_id, creation_idempotency_key, initial_state, "
            "state, execution_binding_id, job_id, binding_preimage_hash, claim_owner, claim_generation, "
            "last_error, intent_created_at, intent_updated_at"
        )
        connection.execute(
            f"INSERT INTO thread_execution_intents ({columns}) SELECT {columns} FROM thread_execution_intents_v24"
        )
        connection.execute("DROP TABLE thread_execution_intents_v24")
        connection.execute(_IDX_THREAD_EXECUTION_INTENT_THREAD_DDL)
        connection.execute(_IDX_THREAD_EXECUTION_INTENT_STATE_DDL)
        connection.execute("PRAGMA user_version=25")
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("会话控制库归档候选完整性校验失败")
