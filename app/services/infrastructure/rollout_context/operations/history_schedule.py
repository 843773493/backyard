"""工作区 rollout 清理的到期索引。回收资格归原 Thread 存储。"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4
from zlib import crc32

import portalocker

from app.core.filesystem import native_io_path
from app.core.sqlite_state import SQLiteStateDatabase, load_sql

_MIGRATIONS: Annotated[
    tuple[str, ...],
    "backyard.version:rollout-history-prune.sqlite",
    "backyard.contract-files:migrations/*.sql",
] = ("migrations/001.sql", "migrations/002.sql")

HISTORY_PRUNE_SCHEMA_VERSION = len(_MIGRATIONS)
HISTORY_PRUNE_INTERVAL = timedelta(minutes=30)
HISTORY_PRUNE_BATCH = 32


def history_schedule_path(sessions_dir: Path) -> Path:
    return sessions_dir.parent / "state/rollout-history-prune.sqlite"


def _schema_sql() -> tuple[str, ...]:
    return tuple(load_sql(__package__, name) for name in _MIGRATIONS)


def preview_history_schedule(sessions_dir: Path) -> int | None:
    return SQLiteStateDatabase.preview_upgrade(
        history_schedule_path(sessions_dir), _schema_sql(),
    )


def upgrade_history_schedule(sessions_dir: Path) -> None:
    """调用方持有 Workspace 独占进程所有权，开放共享访问前升级。"""
    database = SQLiteStateDatabase(
        path=history_schedule_path(sessions_dir),
        schema_version=HISTORY_PRUNE_SCHEMA_VERSION,
        migrations=_schema_sql(),
    )
    database.close()


@dataclass(frozen=True, slots=True)
class HistoryPruneDue:
    session_id: str
    thread_id: str
    token: str


@dataclass(frozen=True, slots=True)
class OutputPublication:
    execution_id: str
    filename: str
    sha256: str
    locator: str
    kind: str


class RolloutHistorySchedule:
    def __init__(self, path: Path) -> None:
        self._database = SQLiteStateDatabase(
            path=path,
            schema_version=HISTORY_PRUNE_SCHEMA_VERSION,
            migrations=_schema_sql(),
            allow_shared_processes=True,
        )

    def close(self) -> None:
        self._database.close()

    def register(self, session_id: str, thread_id: str) -> None:
        """原 Thread 写锁内先登记。待领取时只提前期限，已领取时撤销旧结算资格。"""
        with self._database.borrow() as connection:
            self._register(connection, session_id, thread_id)

    @staticmethod
    def _register(connection, session_id: str, thread_id: str) -> None:
        connection.execute(
            "INSERT INTO history_prune_due VALUES (?, ?, ?, 'pending') "
            "ON CONFLICT(session_id, thread_id) DO UPDATE SET "
            "due_at=min(due_at, excluded.due_at), token=excluded.token "
            "WHERE token<>excluded.token OR due_at>excluded.due_at",
            (session_id, thread_id, datetime.now(UTC).isoformat()),
        )

    def _output_lock(self, session_id: str) -> portalocker.Lock:
        # 发布与维护只串行化同一分片。写文件、fsync 和摘要校验均不持工作区 SQLite 写锁。
        stripe = crc32(session_id.encode()) % 64
        path = self._database.path.with_suffix(f".outputs-{stripe}.lock")
        return portalocker.Lock(native_io_path(path), mode="a+b", timeout=30, check_interval=0.02)

    @contextmanager
    def publication(self, session_id: str, thread_id: str, output: OutputPublication, path: Path) -> Iterator[str | None]:
        """登记先于任何落盘。未登记的已有文件只校验字节，不认领。"""
        identity = (session_id, thread_id, output.filename)
        facts = (output.execution_id, output.sha256, output.locator, output.kind)
        with self._output_lock(session_id):
            with self._database.borrow() as connection, connection:
                row = connection.execute(
                    "SELECT execution_id,sha256,locator,kind,state,staging FROM output_publications "
                    "WHERE session_id=? AND thread_id=? AND filename=?", identity,
                ).fetchone()
                if row is not None:
                    if tuple(row[:4]) != facts or row[4] == "released":
                        raise RuntimeError("工具制品发布身份冲突或所属历史已释放")
                    staging = row[5]
                elif path.exists():
                    staging = None
                else:
                    staging = uuid4().hex
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "INSERT INTO output_publications(session_id,thread_id,filename,execution_id,sha256,locator,kind,state,staging) "
                        "VALUES (?,?,?,?,?,?,?,'pending',?)", (*identity, *facts, staging),
                    )
                    self._register(connection, session_id, thread_id)
            yield staging

    def forget_session(self, session_id: str) -> None:
        """会话删除已排空所有执行，整个物理目录交由原隔离与删除流程处理。"""
        with self._output_lock(session_id), self._database.borrow() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM output_publications WHERE session_id=?", (session_id,))
            connection.execute("DELETE FROM history_prune_due WHERE session_id=?", (session_id,))

    def release_outputs(self, session_id: str, thread_id: str) -> None:
        """原删除 owner 排空资源、释放共享依赖并删除 Thread 后才调用。"""
        with self._output_lock(session_id), self._database.borrow() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "UPDATE output_publications SET state='released' WHERE session_id=? AND thread_id=?",
                (session_id, thread_id),
            ).rowcount:
                self._register(connection, session_id, thread_id)

    def has_outputs(self, item: HistoryPruneDue, *, released: bool) -> bool:
        with self._database.borrow() as connection:
            return connection.execute(
                "SELECT 1 FROM output_publications WHERE session_id=? AND thread_id=? AND state=? LIMIT 1",
                (item.session_id, item.thread_id, "released" if released else "pending"),
            ).fetchone() is not None

    def collect_outputs(
        self, item: HistoryPruneDue, *, released: bool, decide: Callable[[OutputPublication, str], bool | None],
    ) -> tuple[int, bool]:
        """每批只处理已登记的候选。True 受保护，False 可释放，None 留给原操作结算。"""
        owner = item.session_id, item.thread_id
        with self._output_lock(item.session_id), self._database.borrow() as connection:
            rows = connection.execute(
                "SELECT execution_id,filename,sha256,locator,kind,staging FROM output_publications "
                "WHERE session_id=? AND thread_id=? AND state=? ORDER BY checked_at,filename LIMIT ?",
                (*owner, "released" if released else "pending", HISTORY_PRUNE_BATCH),
            ).fetchall()
            decisions = [(row[1], decide(OutputPublication(*row[:5]), row[5])) for row in rows]
            now = datetime.now(UTC).isoformat()
            removed = 0
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                for filename, keep in decisions:
                    if keep is False:
                        connection.execute("DELETE FROM output_publications WHERE session_id=? AND thread_id=? AND filename=?",
                                           (*owner, filename))
                        removed += 1
                    else:
                        connection.execute(
                            "UPDATE output_publications SET state=?,checked_at=? WHERE session_id=? AND thread_id=? AND filename=?",
                            ("retained" if keep else "pending", now, *owner, filename),
                        )
            return removed, len(rows) == HISTORY_PRUNE_BATCH or any(keep is None for _, keep in decisions)

    def claim_due(self, now: datetime) -> tuple[HistoryPruneDue, ...]:
        """领取时才写结算令牌。崩溃后仍按原期限重新领取，旧令牌不能结算。"""
        with self._database.borrow() as connection, connection:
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
        with self._database.borrow() as connection:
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
        with self._database.borrow() as connection:
            row = connection.execute("SELECT session_id, thread_id FROM history_prune_bootstrap").fetchone()
            return (row[0], row[1]) if row is not None else None

    def bootstrap_page(
        self, position: tuple[str, str] | None, owners: Sequence[tuple[str, str]], *, now: datetime,
    ) -> None:
        """登记与游标同事务提交，重启从最后完成的小批继续。"""
        with self._database.borrow() as connection, connection:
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
