"""工作区 rollout 清理的到期索引。回收资格归原 Thread 存储。"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from app.core.sqlite_state import SQLiteStateDatabase, load_sql

_MIGRATIONS: Annotated[
    tuple[str, ...],
    "backyard.version:rollout-history-prune.sqlite",
    "backyard.contract-files:migrations/*.sql",
] = ("migrations/001.sql",)

HISTORY_PRUNE_SCHEMA_VERSION = len(_MIGRATIONS)
HISTORY_PRUNE_INTERVAL = timedelta(minutes=30)
HISTORY_PRUNE_BATCH = 32


def history_schedule_path(sessions_dir: Path) -> Path:
    return sessions_dir.parent / "state/rollout-history-prune.sqlite"


def preview_history_schedule(sessions_dir: Path) -> int | None:
    return SQLiteStateDatabase.preview_upgrade(
        history_schedule_path(sessions_dir), tuple(load_sql(__package__, name) for name in _MIGRATIONS),
    )


@dataclass(frozen=True, slots=True)
class HistoryPruneDue:
    session_id: str
    thread_id: str
    token: str


class RolloutHistorySchedule:
    def __init__(self, path: Path) -> None:
        self._database = SQLiteStateDatabase(
            path=path,
            schema_version=HISTORY_PRUNE_SCHEMA_VERSION,
            migrations=tuple(load_sql(__package__, name) for name in _MIGRATIONS),
            allow_shared_processes=True,
        )

    def register(self, session_id: str, thread_id: str) -> None:
        """原 Thread 写锁内先登记。待领取时只提前期限，已领取时撤销旧结算资格。"""
        with closing(self._database.connection()) as connection:
            connection.execute(
                "INSERT INTO history_prune_due VALUES (?, ?, ?, 'pending') "
                "ON CONFLICT(session_id, thread_id) DO UPDATE SET "
                "due_at=min(due_at, excluded.due_at), token=excluded.token "
                "WHERE token<>excluded.token OR due_at>excluded.due_at",
                (session_id, thread_id, datetime.now(UTC).isoformat()),
            )

    def claim_due(self, now: datetime) -> tuple[HistoryPruneDue, ...]:
        """领取时才写结算令牌。崩溃后仍按原期限重新领取，旧令牌不能结算。"""
        with closing(self._database.connection()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            batch = tuple(HistoryPruneDue(*row, uuid4().hex) for row in connection.execute(
                "SELECT session_id, thread_id FROM history_prune_due WHERE due_at<=? "
                "ORDER BY due_at, session_id, thread_id LIMIT ?",
                (now.isoformat(), HISTORY_PRUNE_BATCH),
            ))
            connection.executemany(
                "UPDATE history_prune_due SET token=? WHERE session_id=? AND thread_id=?",
                ((item.token, item.session_id, item.thread_id) for item in batch),
            )
            return batch

    def settle(self, item: HistoryPruneDue, *, next_due: datetime | None = None) -> None:
        key = (item.session_id, item.thread_id, item.token)
        with closing(self._database.connection()) as connection:
            if next_due is None:
                connection.execute(
                    "DELETE FROM history_prune_due WHERE session_id=? AND thread_id=? AND token=?", key,
                )
            else:
                connection.execute(
                    "UPDATE history_prune_due SET due_at=?, token='pending' WHERE session_id=? AND thread_id=? AND token=?",
                    (next_due.isoformat(), *key),
                )

    def bootstrap_position(self) -> tuple[str, str] | None:
        with closing(self._database.connection()) as connection:
            row = connection.execute("SELECT session_id, thread_id FROM history_prune_bootstrap").fetchone()
            return (row[0], row[1]) if row is not None else None

    def bootstrap_page(
        self, position: tuple[str, str] | None, owners: Sequence[tuple[str, str]], *, now: datetime,
    ) -> None:
        """登记与游标同事务提交，重启从最后完成的小批继续。"""
        with closing(self._database.connection()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                "INSERT INTO history_prune_due VALUES (?, ?, ?, 'pending') ON CONFLICT DO NOTHING",
                ((session, thread, now.isoformat()) for session, thread in owners),
            )
            if position is None:
                connection.execute("DELETE FROM history_prune_bootstrap WHERE singleton=1")
            else:
                connection.execute(
                    "UPDATE history_prune_bootstrap SET session_id=?, thread_id=? WHERE singleton=1", position,
                )
