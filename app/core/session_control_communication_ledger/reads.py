"""通信 ledger 只读路径:取行 helper 与状态索引/单条读取方法族。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from .records import (
    CommunicationInboxRecord,
    CommunicationOutboxRecord,
    _communication_inbox_from_row,
    _communication_outbox_from_row,
)
from .schema import _COMMUNICATION_INBOX_COLUMNS, _COMMUNICATION_OUTBOX_COLUMNS


def _fetch_inbox_row(
    connection: sqlite3.Connection, communication_id: str
) -> sqlite3.Row | None:
    """按 communication_id 取 inbox 行投影；缺失返回 None。

    inbox 的十余处判态/回读共用本查询，避免同一 SELECT 在多处复制；
    各调用点仍各自决定缺失时的错误文案与分支。
    """
    return connection.execute(
        f"SELECT {_COMMUNICATION_INBOX_COLUMNS} "
        "FROM communication_inbox WHERE communication_id = ?",
        (communication_id,),
    ).fetchone()


def _fetch_outbox_row_by_operation(
    connection: sqlite3.Connection, send_operation_id: str
) -> sqlite3.Row | None:
    """按 send_operation_id（operation 层 PK）取 outbox 行；缺失返回 None。"""
    return connection.execute(
        f"SELECT {_COMMUNICATION_OUTBOX_COLUMNS} "
        "FROM communication_outbox WHERE send_operation_id = ?",
        (send_operation_id,),
    ).fetchone()


def _fetch_outbox_row_by_communication(
    connection: sqlite3.Connection, communication_id: str
) -> sqlite3.Row | None:
    """按 communication_id（communication 层 UNIQUE）取 outbox 行；缺失返回 None。"""
    return connection.execute(
        f"SELECT {_COMMUNICATION_OUTBOX_COLUMNS} "
        "FROM communication_outbox WHERE communication_id = ?",
        (communication_id,),
    ).fetchone()



# reply 因果证明字段表：(本库行取值的列, 本次对应端点)。被回复行方向必须相反。
_OUTBOX_REPLY_DIRECTION_FIELDS = (
    ("source_gateway_id", "target_gateway_id"),
    ("source_workspace_id", "target_workspace_id"),
    ("source_session_id", "target_session_id"),
    ("source_thread_id", "target_thread_id"),
    ("target_gateway_id", "source_gateway_id"),
    ("target_workspace_id", "source_workspace_id"),
    ("session_id", "session_id"),
    ("target_thread_id", "source_thread_id"),
)
_INBOX_REPLY_DIRECTION_FIELDS = (
    ("target_gateway_id", "source_gateway_id"),
    ("target_workspace_id", "source_workspace_id"),
    ("target_session_id", "source_session_id"),
    ("target_thread_id", "source_thread_id"),
    ("session_id", "session_id"),
    ("source_gateway_id", "target_gateway_id"),
    ("source_workspace_id", "target_workspace_id"),
    ("source_thread_id", "target_thread_id"),
)


def unsettled_legacy_communication(
    connection: sqlite3.Connection, *, schema_version: int,
) -> str | None:
    """定位仍需原投递规则的操作，已绑定历史不参与升级裁决。"""
    legacy = "queue_dispatch_policy<>'after_execution'"
    if schema_version >= 26:
        legacy += " OR json_extract(collaboration_json,'$.directed') IS NOT NULL"
    pending = connection.execute(
        f"SELECT communication_id FROM communication_inbox WHERE state='target_accepted' AND ({legacy}) "
        "UNION ALL SELECT communication_id FROM communication_outbox "
        f"WHERE state IN ('accepted','routing') AND ({legacy}) LIMIT 1",
    ).fetchone()
    return None if pending is None else str(pending[0])


def _ensure_reply_direction(
    row: sqlite3.Row,
    fields: tuple[tuple[str, str], ...],
    endpoints: dict[str, str],
    *,
    session_id: str,
    reply_to_communication_id: str,
    mismatch_message: str,
) -> None:
    """逐字段核对被回复行方向必须与本次相反；任一不符 fail closed。"""
    if not all(str(row[column]) == endpoints[expected] for column, expected in fields):
        raise RuntimeError(
            f"{mismatch_message}: session_id={session_id!r}, "
            f"reply_to={reply_to_communication_id!r}"
        )


class ReadsMixin:
    """通信 ledger 只读路径:取行 helper 与状态索引/单条读取方法族。"""

    def local_result_operations(self, admission_ids: tuple[str, ...]) -> tuple[str, ...]:
        """收件采用不回写 Job。按本次队列提交的精确准入身份找回同会话显式回报。"""
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT outgoing.send_operation_id FROM communication_inbox incoming "
            "JOIN communication_outbox outgoing USING (communication_id) "
            "WHERE incoming.admission_id IN (SELECT value FROM json_each(?)) AND incoming.kind='result' "
            "AND outgoing.session_id=outgoing.target_session_id "
            "AND outgoing.source_workspace_id=outgoing.target_workspace_id "
            "AND outgoing.source_gateway_id=outgoing.target_gateway_id "
            "ORDER BY incoming.acceptance_sequence",
            (json.dumps(admission_ids),),
        )
        return tuple(row[0] for row in rows)

    def get_communication_outbox(self, send_operation_id: str) -> CommunicationOutboxRecord | None:
        self._ensure_open()
        row = _fetch_outbox_row_by_operation(self._connection, send_operation_id)
        return None if row is None else _communication_outbox_from_row(row)

    def find_communication_outbox_by_id(self, communication_id: str) -> CommunicationOutboxRecord | None:
        self._ensure_open()
        row = _fetch_outbox_row_by_communication(self._connection, communication_id)
        return None if row is None else _communication_outbox_from_row(row)

    def list_pending_communication_outboxes(
        self, *, source_thread_id: str | None = None, first_only: bool = False,
    ) -> tuple[CommunicationOutboxRecord, ...]:
        self._ensure_open()
        thread_clause = " AND source_thread_id=?" if source_thread_id is not None else ""
        parameters = (source_thread_id,) if source_thread_id is not None else ()
        rows = self._connection.execute(
            f"SELECT {_COMMUNICATION_OUTBOX_COLUMNS} FROM communication_outbox "
            f"WHERE state IN ('accepted','routing'){thread_clause} ORDER BY created_at,send_operation_id" + (" LIMIT 1" if first_only else ""),
            parameters,
        ).fetchall()
        return tuple(_communication_outbox_from_row(row) for row in rows)

    def list_target_accepted_communication_inboxes(
        self, *, target_thread_id: str | None = None, first_only: bool = False,
    ) -> tuple[CommunicationInboxRecord, ...]:
        """worker 恢复用状态索引：只查 target_accepted（不扫目录）。"""
        self._ensure_open()
        thread_clause = " AND target_thread_id=?" if target_thread_id is not None else ""
        parameters = (target_thread_id,) if target_thread_id is not None else ()
        rows = self._connection.execute(
            f"SELECT {_COMMUNICATION_INBOX_COLUMNS} "
            "FROM communication_inbox WHERE state = 'target_accepted' "
            "AND json_extract(collaboration_json, '$.mailbox') IS NOT 1 "
            f"{thread_clause} "
            "AND NOT EXISTS (SELECT 1 FROM session_operation_leases AS lease "
            "WHERE lease.operation_identity='communication-target|' || communication_inbox.communication_id "
            "AND lease.state='completed') "
            "ORDER BY created_at, communication_id" + (" LIMIT 1" if first_only else ""),
            parameters,
        ).fetchall()
        return tuple(_communication_inbox_from_row(row) for row in rows)

    def get_communication_inbox(
        self,
        communication_id: str,
    ) -> CommunicationInboxRecord:
        """读取单条 inbox 投影；不存在抛 KeyError。"""
        self._ensure_open()
        row = _fetch_inbox_row(self._connection, communication_id)
        if row is None:
            raise KeyError(
                "communication inbox 不存在: "
                f"communication_id={communication_id!r}"
            )
        return _communication_inbox_from_row(row)

    def communication_id_for_admission(self, admission_id: str) -> str:
        """按原 Thread 准入的唯一索引定位通信身份。"""
        self._ensure_open()
        row = self._connection.execute(
            "SELECT communication_id FROM communication_inbox WHERE admission_id=?", (admission_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"原准入缺少通信 inbox: admission_id={admission_id}")
        return row[0]

    def pending_thread_communication_ids(self, thread_id: str) -> tuple[str, ...]:
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT communication_id FROM communication_inbox WHERE state='target_accepted' AND target_thread_id=? "
            "ORDER BY created_at,communication_id", (thread_id,),
        )
        return tuple(row[0] for row in rows)

    def get_communication_receipt(self, communication_id: str) -> sqlite3.Row:
        """与原 inbox 同源；不为查询读取正文、幂等预像或错误详情。"""
        self._ensure_open()
        row = self._connection.execute(
            "SELECT communication_id,source_gateway_id,source_workspace_id,source_session_id,source_thread_id,"
            "target_gateway_id,target_thread_id,kind,state,admission_id,job_id,execution_id,turn_id,terminal_outcome,collaboration_json,updated_at "
            "FROM communication_inbox WHERE communication_id=?", (communication_id,),
        ).fetchone()
        if row is None:
            raise KeyError("原通信不存在")
        return row

    def communication_recovery_deadline(self) -> datetime | None:
        """删除后的 receipt/binding 保留原终结时刻起一天；GC 不更新/延长期限。"""
        self._ensure_open()
        row = self._connection.execute(
            "SELECT max(updated_at) FROM (SELECT updated_at FROM communication_outbox "
            "UNION ALL SELECT updated_at FROM communication_inbox)"
        ).fetchone()
        return None if row[0] is None else datetime.fromisoformat(row[0]) + timedelta(days=1)
