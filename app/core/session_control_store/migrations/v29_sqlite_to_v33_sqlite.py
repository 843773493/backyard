"""将已登记的旧控制库迁到精确 Thread 删除和统一信箱结构。"""

import json
import sqlite3
from collections.abc import Callable

from app.core.session_control_store.thread_creation_record import (
    SHARED_FORK_SOURCE_INDEX,
)
from app.core.session_control_thread_catalog.deletion import (
    THREAD_DELETE_OPERATIONS_DDL,
)
from app.core.sqlite_state import _execute_migration_sql, load_sql
from app.domain.background_work import BackgroundMessageDTO
from app.domain.itemized.hashing import sha256_jcs

_OWNER = "app.core.session_control_store"


class UnmappedControlHistoryError(ValueError):
    """源中有当前转换无法保持身份或重放语义的已持久事实。"""


def require_control_upgrade_source(connection: sqlite3.Connection) -> None:
    # TODO: 为含旧团队事件或消费回执的来源建立独立的无损转换。
    # 旧 fanout 与消费回执绑定不可反推的 preimage。不能改造正文后把原
    # 回执当成新版已确认回执，也不能把旧消息当成新消息重新投递。
    for table in (
        "collaboration_members", "collaboration_boards", "collaboration_team_memberships",
        "collaboration_events", "collaboration_fanouts", "background_consumptions",
    ):
        if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None:
            raise UnmappedControlHistoryError(f"控制库的 {table} 含未定义无损转换的旧记录")

def _upgrade_mailbox_messages(connection: sqlite3.Connection) -> None:
    for sequence, message_id, session_id, thread_id, agent_id, source_id, original_hash, raw in connection.execute(
        "SELECT sequence,message_id,session_id,thread_id,agent_id,source_id,preimage_hash,message_json "
        "FROM background_mailbox ORDER BY sequence",
    ):
        message = json.loads(raw)
        if (message["message_id"], message["session_id"], message["thread_id"], message["agent_id"], message["source_id"]) != (
            message_id, session_id, thread_id, agent_id, source_id,
        ) or sha256_jcs({key: value for key, value in message.items() if key != "timestamp"}) != original_hash:
            raise ValueError(f"邮箱旧消息与冻结归属或摘要不符: {message_id}")
        message.pop("agent_id")
        value = BackgroundMessageDTO.model_validate(message)
        connection.execute(
            "UPDATE background_mailbox SET message_json=?,preimage_hash=? WHERE sequence=?",
            (value.model_dump_json(), sha256_jcs(value.model_dump(mode="json", exclude={"timestamp"})), sequence),
        )


def upgrade_control_v29_to_v33(connection: sqlite3.Connection) -> None:
    upgrade_control_to_v33(
        connection, source_version=29,
        upgrade_delete_receipts=lambda candidate: _execute_migration_sql(candidate, THREAD_DELETE_OPERATIONS_DDL),
    )


def upgrade_control_to_v33(
    connection: sqlite3.Connection, *, source_version: int,
    upgrade_delete_receipts: Callable[[sqlite3.Connection], None],
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != source_version:
            raise ValueError(f"子 Thread 删除升级要求会话控制库 v{source_version}")
        require_control_upgrade_source(connection)
        _upgrade_mailbox_messages(connection)
        upgrade_delete_receipts(connection)
        _execute_migration_sql(connection, load_sql(_OWNER, "migrations/v29_sqlite_to_v33_sqlite.sql"))
        for schema in ("collaboration_boards", "collaboration_team_memberships", "idx_background_mailbox_owner"):
            connection.execute(load_sql(_OWNER, f"migrations/{schema}.sql"))
        connection.execute(SHARED_FORK_SOURCE_INDEX)
        if (connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError("子 Thread 删除候选控制库完整性校验失败")
        connection.execute("PRAGMA user_version=33")
