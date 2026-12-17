"""撤回操作只保存选择边界和操作结果；领取、封存继续由原执行库裁决。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

_BATCH_SIZE = 20


def begin_withdrawal(connection: sqlite3.Connection, operation_id: str, scope: dict[str, object]) -> None:
    serialized = json.dumps(scope, sort_keys=True, separators=(",", ":"))
    connection.execute(
        """INSERT INTO communication_withdrawals(operation_id, scope_json, through_sequence, before_sequence)
           SELECT ?, ?, edge, edge + 1 FROM (SELECT coalesce(max(acceptance_sequence), 0) edge FROM communication_inbox)
           WHERE true
           ON CONFLICT(operation_id) DO NOTHING""",
        (operation_id, serialized),
    )
    row = connection.execute(
        "SELECT scope_json FROM communication_withdrawals WHERE operation_id=?", (operation_id,),
    ).fetchone()
    frozen = json.loads(row[0])
    del frozen["message_scopes"]
    if frozen != {key: value for key, value in scope.items() if key != "message_scopes"}:
        raise ValueError("撤回操作的来源、目标、团队登记或方式与原提交不一致")


def withdrawal_operation(connection: sqlite3.Connection, operation_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT scope_json,through_sequence,completed FROM communication_withdrawals WHERE operation_id=?", (operation_id,),
    ).fetchone()
    if row is None:
        raise KeyError("原撤回操作不存在")
    return row


def withdrawal_results(
    connection: sqlite3.Connection, operation_id: str, *, message_scopes: tuple[str, ...], before: int | None = None,
) -> dict[str, object]:
    row = withdrawal_operation(connection, operation_id)
    through, completed = row["through_sequence"], row["completed"]
    results = connection.execute(
        """SELECT r.acceptance_sequence,r.result_json,i.kind FROM communication_withdrawal_results r
           CROSS JOIN communication_inbox i ON i.communication_id=r.communication_id
           WHERE r.operation_id=? AND r.acceptance_sequence<?
           ORDER BY r.acceptance_sequence DESC LIMIT ?""",
        (operation_id, before if before is not None else through + 1, _BATCH_SIZE + 1),
    ).fetchall()
    return {"operation_id": operation_id, "completed": bool(completed), "through_sequence": through,
            "results": [entry for _, raw, kind in results[:_BATCH_SIZE]
                        if raw is not None and ("reply" if kind == "reply" else "send") in message_scopes
                        and (entry := json.loads(raw))["outcome"] != "not_authorized"],
            "next_before": results[_BATCH_SIZE - 1][0] if len(results) > _BATCH_SIZE else None}


def select_withdrawal_candidates(
    connection: sqlite3.Connection, operation_id: str, rollout_index: Path, message_scopes: tuple[str, ...],
) -> list[tuple[int, str, str]]:
    before, completed, encoded_scope = connection.execute(
        "SELECT before_sequence,completed,scope_json FROM communication_withdrawals WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    if completed:
        return []
    previous = connection.execute(
        """SELECT r.acceptance_sequence,r.communication_id,i.kind FROM communication_withdrawal_results r
           CROSS JOIN communication_inbox i ON i.communication_id=r.communication_id
           WHERE r.operation_id=? AND r.result_json IS NULL ORDER BY r.acceptance_sequence DESC LIMIT ?""",
        (operation_id, _BATCH_SIZE),
    ).fetchall()
    if previous:
        return [tuple(row) for row in previous]

    scope = json.loads(encoded_scope)
    authorized = set(scope["message_scopes"]).intersection(message_scopes)
    binding = (
        *scope["source"], scope["target_thread_id"], scope["team_id"], scope["source_revision"],
        int("reply" in authorized), int("send" in authorized), before,
    )
    where = """i.source_gateway_id=? AND i.source_workspace_id=? AND i.source_session_id=? AND i.source_thread_id=?
               AND i.target_thread_id=? AND json_extract(i.collaboration_json,'$.team.team_id') IS ?
               AND json_extract(i.collaboration_json,'$.team.source_revision') IS ?
               AND json_extract(i.collaboration_json,'$.team.sender') IS NULL
               AND (CASE WHEN i.kind='reply' THEN ? = 1 ELSE ? = 1 END)
               AND i.acceptance_sequence < ?"""
    # 绑定后的候选从原 live queue / active Steer 出发，不比较每一条已结算历史。
    # 使用只读 attach；任何写入及领取/封存竞争仍走原 owner。
    has_rollout = rollout_index.is_file()
    sql = ("SELECT i.acceptance_sequence, i.communication_id, i.kind FROM communication_inbox i "
           "WHERE i.state='target_accepted' "
           "AND (json_extract(i.collaboration_json,'$.mailbox') IS NOT 1 OR i.admission_claim_owner IS NULL) AND " + where)
    if has_rollout:
        connection.execute("ATTACH DATABASE ? AS execution_owner", (rollout_index.as_uri() + "?mode=ro",))
        sql += """
        AND NOT EXISTS (
            SELECT 1 FROM execution_owner.runtime_execution_wakeups w JOIN execution_owner.execution_queue q
            ON q.job_id=w.job_id AND q.checkpoint_ns=''
            WHERE w.admission_idempotency_key=i.admission_id AND q.phase<>'queued'
        )
        AND NOT EXISTS (
            SELECT 1 FROM execution_owner.execution_steers s
            WHERE s.checkpoint_ns='' AND s.execution_id=json_extract(i.collaboration_json,'$.directed.execution_id')
              AND s.operation_id=i.admission_id AND s.status<>'pending'
        )
        UNION ALL SELECT i.acceptance_sequence, i.communication_id, i.kind
        FROM execution_owner.execution_queue q CROSS JOIN communication_inbox i ON i.job_id=q.job_id
        WHERE q.checkpoint_ns='' AND q.phase='queued' AND i.state='execution_bound' AND """ + where + """
        UNION ALL SELECT i.acceptance_sequence, i.communication_id, i.kind
        FROM execution_owner.execution_queue q
        CROSS JOIN execution_owner.execution_steers s ON s.execution_id=q.execution_id
        CROSS JOIN communication_inbox i ON i.admission_id=s.operation_id
        WHERE q.checkpoint_ns='' AND q.phase='started' AND s.checkpoint_ns='' AND s.status='pending'
          AND i.state='execution_bound' AND """ + where
    limit = 1 if scope["mode"] == "latest_pending" else _BATCH_SIZE
    try:
        rows = connection.execute(
            sql + " ORDER BY acceptance_sequence DESC LIMIT ?",
            (*binding, *binding, *binding, limit) if has_rollout else (*binding, limit),
        ).fetchall()
    finally:
        if has_rollout:
            connection.execute("DETACH DATABASE execution_owner")
    return [tuple(row) for row in rows]


def record_withdrawal_batch(connection: sqlite3.Connection, operation_id: str, selected: list[tuple[int, str, str]]) -> None:
    if not selected:
        connection.execute("UPDATE communication_withdrawals SET completed=1 WHERE operation_id=?", (operation_id,))
        return
    connection.executemany(
        "INSERT INTO communication_withdrawal_results(operation_id,acceptance_sequence,communication_id) VALUES (?,?,?) "
        "ON CONFLICT(operation_id,acceptance_sequence) DO NOTHING",
        [(operation_id, sequence, communication) for sequence, communication, _ in selected],
    )


def settle_withdrawal_result(connection: sqlite3.Connection, operation_id: str, sequence: int, result: dict[str, object]) -> None:
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":"))
    connection.execute(
        "UPDATE communication_withdrawal_results SET result_json=? WHERE operation_id=? AND acceptance_sequence=? AND result_json IS NULL",
        (encoded, operation_id, sequence),
    )
    state = connection.execute(
        "SELECT json_extract(scope_json,'$.mode') FROM communication_withdrawals WHERE operation_id=?", (operation_id,),
    ).fetchone()[0]
    connection.execute(
        "UPDATE communication_withdrawals SET before_sequence=min(before_sequence, ?), completed=? WHERE operation_id=?",
        (sequence, int(state == "latest_pending"), operation_id),
    )


class WithdrawalsMixin:
    """原接收账本的撤回操作与批次回执。"""

    def begin_communication_withdrawal(self, operation_id: str, scope: dict[str, object]) -> None:
        with self._write_transaction() as connection:
            begin_withdrawal(connection, operation_id, scope)

    def next_communication_withdrawal_batch(
        self, operation_id: str, index_path: Path, message_scopes: tuple[str, ...],
    ) -> list[tuple[int, str, str]]:
        self._ensure_open()
        selected = select_withdrawal_candidates(self._connection, operation_id, index_path, message_scopes)
        with self._write_transaction() as connection:
            record_withdrawal_batch(connection, operation_id, selected)
        return selected

    def settle_communication_withdrawal_item(self, operation_id: str, sequence: int, result: dict[str, object]) -> None:
        with self._write_transaction() as connection:
            settle_withdrawal_result(connection, operation_id, sequence, result)

    def communication_withdrawal_scope(self, operation_id: str) -> dict[str, object]:
        self._ensure_open()
        return json.loads(withdrawal_operation(self._connection, operation_id)["scope_json"])

    def communication_withdrawal_results(
        self, operation_id: str, *, message_scopes: tuple[str, ...], before: int | None = None,
    ) -> dict[str, object]:
        self._ensure_open()
        return withdrawal_results(self._connection, operation_id, message_scopes=message_scopes, before=before)
