"""Session 控制库内按准入顺序读取子线程，原报告和当前活动各自使用冻结身份。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from sqlite3 import Connection, Row

from app.core.session_control_thread_catalog.activity import (
    ACTIVITY_COLUMNS,
    DirectoryActivity,
)


class DirectoryPendingError(RuntimeError):
    """需要释放当前快照，等执行提交或原恢复入口结清。"""


@dataclass(frozen=True, slots=True)
class DirectoryPage:
    rows: list[Row]
    total: int
    revision: int
    more: bool


_VISIBLE = "kind='child' AND archived_at IS NULL AND deletion_revision IS NULL"


def read_directory_page(
    connection: Connection, *, selected: tuple[str, ...] | None,
    report: bool, limit: int, after: tuple[str, str] | None,
    expected_revision: int | None,
) -> DirectoryPage:
    """调用者持有同一读事务。精确查询不受其它 Thread 的待办影响。"""
    revision, = connection.execute("SELECT directory_revision FROM thread_catalog_metadata WHERE id=1").fetchone()
    if expected_revision is not None and revision != expected_revision:
        raise RuntimeError("stale_thread_directory_cursor: Thread 目录成员或顺序已变化，请重新读取")
    ids = " AND thread_id IN (SELECT value FROM json_each(?))"
    args = () if selected is None else (json.dumps(selected),)
    pending = connection.execute(
        "SELECT thread_id FROM thread_catalog WHERE directory_pending IS NOT NULL AND deletion_revision IS NULL"
        + ("" if report else " AND archived_at IS NULL")
        + (ids if selected is not None else "") + " LIMIT 1", args,
    ).fetchone()
    if pending:
        raise DirectoryPendingError(f"Thread 目录等待执行结算，请重试: {pending[0]}")
    where = "kind='child' AND deletion_revision IS NULL" if report else _VISIBLE
    if selected is not None:
        where += ids
    elif after is not None:
        where += " AND (directory_sort_at,thread_id)<(?,?)"
        args = after
    rows = connection.execute(
        "SELECT thread_id,directory_sort_at FROM thread_catalog WHERE " + where
        + " ORDER BY directory_sort_at DESC,thread_id DESC LIMIT ?",
        (*args, limit + 1 if selected is None else len(selected)),
    ).fetchall()
    if selected is not None:
        return DirectoryPage(rows, len(rows), revision, False)
    total, = connection.execute("SELECT COUNT(*) FROM thread_catalog WHERE " + _VISIBLE).fetchone()
    return DirectoryPage(rows[:limit], total, revision, len(rows) > limit)


def read_directory_states(
    connection: Connection, reports: dict[str, str | None],
) -> dict[str, DirectoryActivity]:
    """只取已选中页和主线程的摘要。未绑定的初始委派不公开报告。"""
    states = {}
    for row in connection.execute(
        f"SELECT thread_id,directory_report_id,{ACTIVITY_COLUMNS} FROM thread_catalog "
        "WHERE thread_id IN (SELECT value FROM json_each(?)) AND deletion_revision IS NULL",
        (json.dumps(list(reports)),),
    ):
        tid, report = row[:2]
        state = DirectoryActivity(*row[2:])
        if reports[tid] is not None and (reports[tid] != report or state.report_outcome is None):
            raise DirectoryPendingError(f"Thread 原委派报告尚未核实，请重试: {tid}")
        states[tid] = state
    if states.keys() != reports.keys():
        raise RuntimeError("Thread 目录缺少活动摘要")
    return states
