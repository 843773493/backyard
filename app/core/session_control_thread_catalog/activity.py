"""Thread 目录只保存展示摘要。调用方在原 Thread 写锁内跨库登记和结清。"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, NamedTuple

from app.core.identifier import create_uuid_hex

if TYPE_CHECKING:
    from app.core.session_control_store import SessionControlStore


ACTIVITY_COLUMNS = (
    "directory_accepted_at,directory_turn_id,directory_job_id,directory_execution_id,directory_phase,"
    "directory_outcome,directory_paused,directory_report_outcome,directory_report_turn_id"
)


class DirectoryActivity(NamedTuple):
    accepted_at: str | None
    turn_id: str | None
    job_id: str | None
    execution_id: str | None
    phase: str | None
    outcome: str | None
    paused: bool
    report_outcome: str | None
    report_turn_id: str | None


def bind_report(connection: sqlite3.Connection, thread_id: str, report_id: str) -> None:
    """与初始 intent 同事务冻结，准入可能先于 bound 回执提交。"""
    if connection.execute(
        "UPDATE thread_catalog SET directory_report_id=? "
        "WHERE thread_id=? AND directory_report_id IS NULL AND deletion_revision IS NULL",
        (report_id, thread_id),
    ).rowcount != 1:
        raise RuntimeError(f"Thread 目录初始报告绑定冲突: thread_id={thread_id}")


def pending_threads(control: SessionControlStore) -> list[str]:
    with control.read_transaction() as connection:
        return [row[0] for row in connection.execute(
            "SELECT thread_id FROM thread_catalog WHERE directory_pending IS NOT NULL AND deletion_revision IS NULL"
        )]


def _draining(connection: sqlite3.Connection, thread_id: str) -> bool:
    """删除按影响树逆序排空。只允许尚未排空的原成员结清，不再发布目录摘要。"""
    return connection.execute(
        "SELECT 1 FROM thread_catalog AS target JOIN thread_delete_operations AS op "
        "ON op.committed_revision=target.deletion_revision JOIN json_each(op.impact_tree_json) AS member "
        "WHERE target.thread_id=? AND op.state='deleting' AND member.value->>'thread_id'=target.thread_id "
        "AND member.key < json_array_length(op.impact_tree_json)-op.cleanup_index-op.resources_drained",
        (thread_id,),
    ).fetchone() is not None


def current_activity(
    control: SessionControlStore, thread_id: str, *, settling: bool = False,
) -> tuple[str | None, str | None, DirectoryActivity] | None:
    with control.read_transaction() as connection:
        row = connection.execute(
            f"SELECT directory_pending,directory_report_id,{ACTIVITY_COLUMNS} FROM thread_catalog "
            "WHERE thread_id=? AND deletion_revision IS NULL", (thread_id,),
        ).fetchone()
        if row is None:
            if settling and _draining(connection, thread_id):
                return None
            raise KeyError(f"Thread 目录目标已删除或不存在: thread_id={thread_id}")
    return row[0], row[1], DirectoryActivity(*row[2:])


def register_activity(control: SessionControlStore, thread_id: str, report_id: str | None, settling: bool = False) -> str | None:
    token = create_uuid_hex()
    with control._write_transaction(notify=False) as connection:
        if connection.execute(
            "UPDATE thread_catalog SET directory_pending=? WHERE thread_id=? "
            "AND directory_report_id IS ? AND deletion_revision IS NULL",
            (token, thread_id, report_id),
        ).rowcount != 1:
            if settling and _draining(connection, thread_id):
                return None
            raise RuntimeError(f"Thread 目录登记目标或原报告已变化: thread_id={thread_id}")
    return token


def settle_activity(
    control: SessionControlStore, thread_id: str, token: str, report_id: str | None, activity: DirectoryActivity,
    settling: bool = False,
) -> None:
    try:
        with control._write_transaction(notify=False) as connection:
            if connection.execute(
                f"UPDATE thread_catalog SET directory_pending=NULL,({ACTIVITY_COLUMNS})=(?,?,?,?,?,?,?,?,?) "
                "WHERE thread_id=? AND directory_pending=? AND directory_report_id IS ? AND deletion_revision IS NULL",
                (*activity, thread_id, token, report_id),
            ).rowcount != 1:
                if settling and _draining(connection, thread_id):
                    return
                raise RuntimeError(f"Thread 目录结清目标、代次或原报告已变化: thread_id={thread_id}")
    except Exception as error:
        raise RuntimeError(f"Thread 目录待恢复，请核对 Rollout 已提交的事实，禁止重新执行: thread_id={thread_id}, {error}") from error
    try:
        for topic in ("child_threads", "teams"):
            control.notify_change(control.database_path, topic=topic, affected=(thread_id,))
    except Exception as error:
        raise RuntimeError(f"Thread 目录已结清，通知失败，请重新读取快照: thread_id={thread_id}") from error
