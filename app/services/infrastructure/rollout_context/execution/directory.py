"""只在影响 Thread 目录的执行事务中登记，恢复沿用同一写准入与投影。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.core.session_control_thread_catalog import activity
from app.services.infrastructure.rollout_context.execution.queue import (
    queue_order,
)
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    read_terminal_result,
)

if TYPE_CHECKING:
    from sqlite3 import Connection

    from app.core.session_control_store import SessionControlStore
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def read_directory_activity(
    connection: Connection, session_id: str, thread_id: str, report_id: str | None, *, deferred_version: int | None = None,
) -> activity.DirectoryActivity:
    """只认本地准入，继承的 acceptance 仍属来源。原报告可能尚未准入。"""
    latest = connection.execute(
        "SELECT acceptance.created_at,e.job_id,e.execution_id,e.outcome,turn.turn_id FROM turn_records turn "
        "JOIN turn_acceptances acceptance USING(session_id,thread_id,turn_id) "
        "JOIN executions e ON e.execution_id=COALESCE(turn.last_execution_id,turn.initial_execution_id) "
        "WHERE turn.session_id=? AND turn.thread_id=? "
        "ORDER BY turn.turn_ordinal DESC LIMIT 1",
        (session_id, thread_id),
    ).fetchone()
    outcome = latest[3] if latest else None
    if outcome == "cancelled":
        # 主动打断与普通取消共用执行终态，用户请求身份只保存在原终结回执。
        terminal = read_terminal_result(connection, execution_id=latest[2], turn_id=latest[4])
        if terminal is not None and terminal.interrupt_request_id is not None:
            outcome = "interrupted"
    report = connection.execute(
        "SELECT outcome,turn_id FROM executions WHERE session_id=? AND thread_id=? AND execution_id=?",
        (session_id, thread_id, report_id),
    ).fetchone() if report_id else None
    paused = connection.execute("SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns=''").fetchone() is not None
    current = connection.execute(
        "SELECT job_id,execution_id,phase FROM execution_queue "
        "WHERE checkpoint_ns='' AND phase<>'terminal' "
        f"ORDER BY {queue_order(deferred_version)} LIMIT 1",
    ).fetchone()
    return activity.DirectoryActivity(
        accepted_at=datetime.fromisoformat(latest[0]).astimezone(UTC).isoformat() if latest else None,
        turn_id=latest[4] if latest else None,
        job_id=current[0] if current else latest[1] if latest else None,
        execution_id=current[1] if current else latest[2] if latest else None,
        phase=current[2] if current else None, outcome=outcome, paused=paused,
        report_outcome=report[0] if report else None, report_turn_id=report[1] if report else None,
    )


def recover_directory(storage: RolloutStorage, control: SessionControlStore, session_id: str) -> None:
    for thread_id in activity.pending_threads(control):
        with storage._lock(thread_id, "", session_id=session_id):
            token, report_id, _ = activity.current_activity(control, thread_id)
            if token is None:
                continue
            with storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                updated = read_directory_activity(
                    connection, session_id, thread_id, report_id,
                    deferred_version=storage._deferred_rollout_version(connection),
                )
                storage.reconcile_execution_tail(connection, session_id, thread_id)
            activity.settle_activity(control, thread_id, token, report_id, updated)
