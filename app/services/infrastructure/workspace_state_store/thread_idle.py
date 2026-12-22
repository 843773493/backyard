"""精确 Thread 稳定边界与有界到期索引共用工作区状态库。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Literal

_FIELDS = (
    "session_id, thread_id, boundary_id, agent_id, config_cursor, run_generation, "
    "settled_at, settled_tick, due_at, trigger, entered_by, timer_consumed, selection_revision"
)
_OPEN_TIMER = "trigger = 'at_deadline' AND entered_by IS NULL AND timer_consumed = 0"
IdleTrigger = Literal["at_deadline", "next_activity"]


@dataclass(frozen=True, slots=True)
class ThreadIdleTiming:
    quiet_seconds: int
    trigger: IdleTrigger


@dataclass(frozen=True, slots=True)
class ThreadIdlePeriod:
    session_id: str
    thread_id: str
    boundary_id: str
    agent_id: str
    config_cursor: int
    run_generation: str
    settled_at: float
    settled_tick: float
    due_at: float
    trigger: IdleTrigger
    entered_by: str | None = None
    timer_consumed: int = 0
    selection_revision: int = 1

    def elapsed(self, *, now: float, tick: float, generation: str) -> float:
        if self.run_generation == generation:
            return tick - self.settled_tick
        return now - self.settled_at


class ThreadIdlePeriods:
    def __init__(self, connection: Callable[[], Connection]) -> None:
        self._connection = connection

    def register(self, period: ThreadIdlePeriod) -> None:
        """重复发布同一稳定边界不能复活已认领的周期。"""
        with closing(self._connection()) as connection:
            connection.execute(
                f"""INSERT INTO thread_idle_periods ({_FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)
                ON CONFLICT(session_id, thread_id) DO UPDATE SET
                    boundary_id=excluded.boundary_id, agent_id=excluded.agent_id,
                    config_cursor=excluded.config_cursor, run_generation=excluded.run_generation,
                    settled_at=excluded.settled_at, settled_tick=excluded.settled_tick,
                    due_at=excluded.due_at, trigger=excluded.trigger, entered_by=NULL, timer_consumed=0,
                    request_checked=0, selection_revision=excluded.selection_revision
                WHERE thread_idle_periods.boundary_id != excluded.boundary_id""",
                (period.session_id, period.thread_id, period.boundary_id, period.agent_id,
                 period.config_cursor, period.run_generation, period.settled_at, period.settled_tick,
                 period.due_at, period.trigger, period.selection_revision),
            )

    def register_fork(
        self, session_id: str, thread_id: str, creation_id: str, timing: ThreadIdleTiming | None,
        period: ThreadIdlePeriod | None,
    ) -> bool:
        """同一创建回执的参数与首个周期一次提交，恢复不复活已关闭的周期。"""
        with closing(self._connection()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            inserted = connection.execute(
                "INSERT INTO thread_fork_idle_timing VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, thread_id) DO NOTHING",
                (session_id, thread_id, creation_id, timing.quiet_seconds if timing else None,
                 timing.trigger if timing else None),
            ).rowcount == 1
            if inserted and period is not None:
                connection.execute(
                    f"INSERT INTO thread_idle_periods ({_FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?) "
                    "ON CONFLICT(session_id, thread_id) DO NOTHING",
                    (session_id, thread_id, creation_id, period.agent_id, period.config_cursor,
                     period.run_generation, period.settled_at, period.settled_tick, period.due_at, period.trigger,
                     period.selection_revision),
                )
            connection.commit()
        return inserted and period is not None

    def fork_timing(self, session_id: str, thread_id: str) -> ThreadIdleTiming | None:
        with closing(self._connection()) as connection:
            row = connection.execute(
                "SELECT quiet_seconds, trigger FROM thread_fork_idle_timing WHERE session_id=? AND thread_id=?",
                (session_id, thread_id),
            ).fetchone()
        return None if row is None or row[0] is None else ThreadIdleTiming(*row)

    def has_fork_receipt(self, session_id: str, thread_id: str, creation_id: str) -> bool:
        with closing(self._connection()) as connection:
            return connection.execute(
                "SELECT 1 FROM thread_fork_idle_timing WHERE session_id=? AND thread_id=? AND creation_id=?",
                (session_id, thread_id, creation_id),
            ).fetchone() is not None

    def restore_agent_timing(self, session_id: str, thread_id: str) -> None:
        with closing(self._connection()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "UPDATE thread_fork_idle_timing SET quiet_seconds=NULL, trigger=NULL "
                "WHERE session_id=? AND thread_id=? AND quiet_seconds IS NOT NULL", (session_id, thread_id),
            ).rowcount:
                connection.execute(
                    "DELETE FROM thread_idle_periods WHERE session_id=? AND thread_id=?", (session_id, thread_id),
                )
            connection.commit()

    def enter(self, session_id: str, thread_id: str, execution_id: str) -> None:
        with closing(self._connection()) as connection:
            connection.execute(
                "UPDATE thread_idle_periods SET entered_by=? WHERE session_id=? AND thread_id=? AND entered_by IS NULL",
                (execution_id, session_id, thread_id),
            )

    def for_execution(self, session_id: str, thread_id: str, execution_id: str) -> ThreadIdlePeriod | None:
        with closing(self._connection()) as connection:
            row = connection.execute(
                f"SELECT {_FIELDS} FROM thread_idle_periods WHERE session_id=? AND thread_id=? AND entered_by=?",
                (session_id, thread_id, execution_id),
            ).fetchone()
        return None if row is None else ThreadIdlePeriod(*row)

    def claimed(self, session_id: str, thread_id: str, boundary_id: str) -> ThreadIdlePeriod | None:
        with closing(self._connection()) as connection:
            row = connection.execute(
                f"SELECT {_FIELDS} FROM thread_idle_periods WHERE session_id=? AND thread_id=? "
                "AND boundary_id=? AND timer_consumed=1 AND NOT (trigger='at_deadline' AND request_checked=1)",
                (session_id, thread_id, boundary_id),
            ).fetchone()
        return None if row is None else ThreadIdlePeriod(*row)

    def check_first_request(self, period: ThreadIdlePeriod, execution_id: str) -> bool:
        with closing(self._connection()) as connection:
            return connection.execute(
                "UPDATE thread_idle_periods SET request_checked=1 WHERE session_id=? AND thread_id=? "
                "AND boundary_id=? AND entered_by=? AND request_checked=0",
                (period.session_id, period.thread_id, period.boundary_id, execution_id),
            ).rowcount == 1

    def next_deadline(self) -> float | None:
        with closing(self._connection()) as connection:
            row = connection.execute(
                f"SELECT due_at FROM thread_idle_periods WHERE {_OPEN_TIMER} ORDER BY due_at LIMIT 1",
            ).fetchone()
        return None if row is None else row[0]

    def deadlines(self, now: float) -> tuple[ThreadIdlePeriod, ...]:
        with closing(self._connection()) as connection:
            return tuple(ThreadIdlePeriod(*row) for row in connection.execute(
                f"SELECT {_FIELDS} FROM thread_idle_periods WHERE {_OPEN_TIMER} AND due_at <= ? "
                "ORDER BY due_at, session_id, thread_id LIMIT 64", (now,),
            ))

    def claim(self, period: ThreadIdlePeriod, *, execution_id: str | None = None) -> bool:
        """到期线程和前台请求共享同一个消耗位。"""
        with closing(self._connection()) as connection:
            return connection.execute(
                "UPDATE thread_idle_periods SET timer_consumed=1 WHERE session_id=? AND thread_id=? AND boundary_id=? "
                "AND entered_by IS ? AND timer_consumed=0",
                (period.session_id, period.thread_id, period.boundary_id, execution_id),
            ).rowcount == 1

    def defer(self, period: ThreadIdlePeriod, *, until: float) -> None:
        """墙钟前跳时只调整唤醒点，原静默起点保持不变。"""
        with closing(self._connection()) as connection:
            connection.execute(
                f"UPDATE thread_idle_periods SET due_at=? WHERE session_id=? AND thread_id=? "
                f"AND boundary_id=? AND {_OPEN_TIMER}",
                (until, period.session_id, period.thread_id, period.boundary_id),
            )

    def clear(self, session_id: str, thread_id: str | None = None, *, deleted: bool = False) -> None:
        with closing(self._connection()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            where, values = ("session_id=?", (session_id,)) if thread_id is None else (
                "session_id=? AND thread_id=?", (session_id, thread_id),
            )
            connection.execute(f"DELETE FROM thread_idle_periods WHERE {where}", values)
            if deleted:
                connection.execute(f"DELETE FROM thread_fork_idle_timing WHERE {where}", values)
            connection.commit()
