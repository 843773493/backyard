"""原消息流活动投影的定向 SQLite 读取。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from app.core.config_migration_guard import require_settled_config_migration
from app.core.filesystem import atomic_write, native_io_path
from app.core.sqlite_state import SQLiteStateDatabase, load_sql, sqlite_file_uri
from app.schemas.internal_v2.thread_notices import (
    NOTICE_PAGE_SIZE,
    ThreadActivityNotice,
    ThreadActivityNoticePage,
)

_MIGRATION_FILES: Annotated[
    tuple[str, ...], "backyard.version:message-stream-activity.sqlite", "backyard.contract-files:migrations/*.sql",
] = ("migrations/001_activity_index.sql", "migrations/v1_sqlite_to_v2_sqlite.sql")
_MIGRATIONS = tuple(load_sql(__package__, file) for file in _MIGRATION_FILES)
ACTIVITY_INDEX_SCHEMA_VERSION = len(_MIGRATIONS)
_ActivityRows = dict[str, tuple[int, str, str, str | None]]
_STREAM_COLUMNS = (
    "stream_id, thread_id, turn_id, execution_id, job_id, terminal_commit_id, terminal_outcome, "
    "retire_after, process_files, retirement_state"
)


@dataclass(frozen=True, slots=True)
class StreamRecord:
    stream_id: str
    thread_id: str
    turn_id: str
    execution_id: str | None
    job_id: str | None
    terminal_commit_id: int | None
    terminal_outcome: str | None
    retire_after: int | None
    process_files: int | None
    retirement_state: int

    @property
    def expired(self) -> bool:
        return self.retirement_state != 0


def _failed_activity_rows(state: Mapping[str, Any], activity_id: str | None = None) -> _ActivityRows:
    rows: _ActivityRows = {}
    for position, activity in enumerate(state["activities"]):
        if activity_id is not None and activity["activity_id"] != activity_id:
            continue
        if activity["kind"] == "context.compaction" or activity["status"] not in {"failed", "unknown"}:
            continue
        # 主执行已呈现同一终态，仍保留此前独立失败。
        if state["stream_status"] == "failed" and activity.get("completion_reason") == "execution_lost":
            continue
        identity = f"activity:{state['turn_stream_id']}:{activity['activity_id']}"
        body = activity.get("summary") or activity.get("detail_error")
        rows[identity] = (position, activity["kind"], activity["status"], body[:1024] if body else None)
        if activity_id is not None:
            break
    return rows


class MessageStreamIndex:
    def __init__(self, stream_dir: Path) -> None:
        self.path = stream_dir / "activity-index.sqlite"
        # 位于 Session 节点，整个过程文件目录丢失时也能识别权威索引缺失。
        self._required = native_io_path(stream_dir.parent / ".message-stream-index-v2")

    def available(self) -> bool:
        exists = native_io_path(self.path).is_file()
        if not exists and self._required.exists():
            raise RuntimeError(f"已启用回收的消息流活动索引缺失: {self.path}")
        return exists

    def preview(self) -> int | None:
        if self.available():
            require_settled_config_migration(self.path)
            previous = SQLiteStateDatabase.preview_upgrade(self.path, _MIGRATIONS)
            if self.published and previous is not None:
                raise RuntimeError(f"消息流索引已登记结算，不能打开较旧结构: {self.path}")
            return previous
        return None

    @property
    def published(self) -> bool:
        return self._required.exists()

    def prepare(self) -> None:
        self.available()
        required = self.published
        with SQLiteStateDatabase(
            path=self.path, schema_version=ACTIVITY_INDEX_SCHEMA_VERSION, migrations=_MIGRATIONS, require_current=required,
        ):
            pass
        if not required:
            atomic_write(self._required, "2\n")

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(sqlite_file_uri(self.path) + f"?mode={mode}", uri=True)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with connection:
                yield connection

    @staticmethod
    def _set_current(connection: sqlite3.Connection, stream_id: str, thread_id: str, turn_id: str) -> None:
        connection.execute(
            "UPDATE activity_streams SET is_current=0 WHERE thread_id=? AND turn_id=? AND is_current=1 AND stream_id!=?",
            (thread_id, turn_id, stream_id),
        )
        connection.execute("UPDATE activity_streams SET is_current=1 WHERE stream_id=? AND is_current=0", (stream_id,))

    def recover(self, state: Mapping[str, Any], *, current: bool | None = None) -> None:
        stream, thread, turn = (state[key] for key in ("turn_stream_id", "thread_id", "turn_id"))
        rows = _failed_activity_rows(state)
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT INTO activity_streams (stream_id, thread_id, turn_id, execution_id) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(stream_id) DO NOTHING",
                (stream, thread, turn, state.get("execution_id")),
            )
            source = connection.execute(
                "SELECT thread_id, turn_id, execution_id, retirement_state FROM activity_streams WHERE stream_id=?",
                (stream,),
            ).fetchone()
            if source[:2] != (thread, turn) or source[3] or (
                state.get("execution_id") is not None and source[2] != state["execution_id"]
            ):
                raise RuntimeError(f"消息流活动索引与原过程归属冲突: stream_id={stream}")
            existing = {row[0]: row[1:] for row in connection.execute(
                "SELECT notice_id, position, kind, status, message FROM failed_activities WHERE stream_id=?", (stream,),
            )}
            self._apply(connection, stream, existing, rows)
            if current:
                self._set_current(connection, stream, thread, turn)
            elif current is False:
                connection.execute("UPDATE activity_streams SET is_current=0 WHERE stream_id=? AND is_current=1", (stream,))

    def stream(self, stream_id: str) -> StreamRecord | None:
        with self._connection() as connection:
            row = connection.execute(
                f"SELECT {_STREAM_COLUMNS} FROM activity_streams WHERE stream_id=?", (stream_id,),
            ).fetchone()
            return StreamRecord(*row) if row else None

    def execution_stream(self, thread_id: str, turn_id: str, execution_id: str) -> StreamRecord | None:
        with self._connection() as connection:
            row = connection.execute(
                f"SELECT {_STREAM_COLUMNS} FROM activity_streams WHERE thread_id=? AND turn_id=? AND execution_id=?",
                (thread_id, turn_id, execution_id),
            ).fetchone()
            return StreamRecord(*row) if row else None

    def retained_streams(self) -> dict[str, StreamRecord]:
        """启动核对已登记的原件及身份，无需读取已回收的索引行。"""
        with self._connection() as connection:
            return {row[0]: StreamRecord(*row) for row in connection.execute(
                f"SELECT {_STREAM_COLUMNS} FROM activity_streams WHERE retirement_state=0"
            )}

    def expired_streams(self, stream_ids: set[str]) -> set[str]:
        if not stream_ids:
            return set()
        with self._connection() as connection:
            return {stream_id for stream_id in stream_ids if connection.execute(
                "SELECT 1 FROM activity_streams WHERE stream_id=? AND retirement_state!=0", (stream_id,),
            ).fetchone() is not None}

    def settle(
        self, stream_id: str, execution_id: str, job_id: str, commit_id: int, outcome: str,
        settled_at: int, process_files: int,
    ) -> None:
        with self._connection(write=True) as connection:
            result = connection.execute(
                "UPDATE activity_streams SET execution_id=?, job_id=?, terminal_commit_id=?, terminal_outcome=?, "
                "retire_after=?, process_files=? WHERE stream_id=? AND retirement_state=0 "
                "AND (execution_id IS NULL OR execution_id=?) AND (job_id IS NULL OR job_id=?) "
                "AND (terminal_commit_id IS NULL OR terminal_commit_id<?)",
                (execution_id, job_id, commit_id, outcome, settled_at, process_files,
                 stream_id, execution_id, job_id, commit_id),
            )
            if not result.rowcount:
                row = connection.execute(
                    "SELECT execution_id, job_id, terminal_commit_id, terminal_outcome, retirement_state "
                    "FROM activity_streams WHERE stream_id=?", (stream_id,),
                ).fetchone()
                if row != (execution_id, job_id, commit_id, outcome, 0):
                    raise RuntimeError(f"消息流结算交接与已登记身份冲突: stream_id={stream_id}")

    def retirement_candidates(
        self, *, after: tuple[int, str], limit: int,
    ) -> list[tuple[int, str]]:
        # 沿用原索引字段记录交接和排序。旧值即使在未来也已经完成交接。
        with self._connection() as connection:
            return connection.execute(
                "SELECT retire_after, stream_id FROM activity_streams WHERE retirement_state < 2 "
                "AND retire_after IS NOT NULL AND (retire_after, stream_id)>(?,?) "
                "ORDER BY retire_after, stream_id LIMIT ?", (*after, limit),
            ).fetchall()

    def publish_expiry(self, stream: StreamRecord) -> None:
        with self._connection(write=True) as connection:
            updated = connection.execute(
                "UPDATE activity_streams SET retirement_state=1 WHERE stream_id=? "
                "AND retirement_state=0 AND terminal_commit_id=?",
                (stream.stream_id, stream.terminal_commit_id),
            )
            if not updated.rowcount:
                raise RuntimeError(f"消息流过期发布与原结算冲突: stream_id={stream.stream_id}")

    def finish_cleanup(self, stream_id: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "UPDATE activity_streams SET retirement_state=2 WHERE stream_id=? AND retirement_state=1", (stream_id,),
            )

    def begin_thread_cleanup(self, thread_id: str) -> set[str]:
        """目录已提交删除，先关闭过程读取，保留身份供中断后继续清理。"""
        with self._connection(write=True) as connection:
            return {row[0] for row in connection.execute(
                "UPDATE activity_streams SET is_current=0, retirement_state=max(retirement_state, 1) "
                "WHERE thread_id=? RETURNING stream_id", (thread_id,),
            )}

    def finish_thread_cleanup(self, thread_id: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                "DELETE FROM failed_activities WHERE stream_id IN "
                "(SELECT stream_id FROM activity_streams WHERE thread_id=?)", (thread_id,),
            )
            connection.execute("DELETE FROM activity_streams WHERE thread_id=?", (thread_id,))

    @staticmethod
    def _apply(connection: sqlite3.Connection, stream: str, previous: _ActivityRows, rows: _ActivityRows) -> None:
        connection.executemany(
            "DELETE FROM failed_activities WHERE stream_id=? AND notice_id=?",
            ((stream, identity) for identity in previous.keys() - rows.keys()),
        )
        connection.executemany(
            "INSERT INTO failed_activities (stream_id, notice_id, position, kind, status, message) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(stream_id, notice_id) DO UPDATE SET position=excluded.position, kind=excluded.kind, "
            "status=excluded.status, message=excluded.message",
            ((stream, identity, *row) for identity, row in rows.items() if previous.get(identity) != row),
        )

    def update(self, state: Mapping[str, Any], next_state: Mapping[str, Any], activity_id: str | None) -> None:
        previous, rows = _failed_activity_rows(state, activity_id), _failed_activity_rows(next_state, activity_id)
        if previous != rows:
            with self._connection(write=True) as connection:
                self._apply(connection, state["turn_stream_id"], previous, rows)

    def first_page(self, thread_id: str, turn_id: str, execution_id: str | None) -> ThreadActivityNoticePage:
        with self._connection() as connection:
            clause, values = ("is_current=1", ()) if execution_id is None else ("execution_id=?", (execution_id,))
            source = connection.execute(
                f"SELECT stream_id FROM activity_streams WHERE thread_id=? AND turn_id=? AND {clause}",
                (thread_id, turn_id, *values),
            ).fetchone()
            if source is None:
                return ThreadActivityNoticePage()
            return self._page(connection, source[0])

    def adjacent_page(
        self, thread_id: str, stream_id: str, notice_id: str, *, newer: bool,
    ) -> ThreadActivityNoticePage | None:
        with self._connection() as connection:
            cursor = connection.execute(
                "SELECT a.position FROM failed_activities a JOIN activity_streams s USING (stream_id) "
                "WHERE s.thread_id=? AND a.stream_id=? AND a.notice_id=?",
                (thread_id, stream_id, notice_id),
            ).fetchone()
            return self._page(connection, stream_id, cursor[0], newer=newer) if cursor is not None else None

    @staticmethod
    def _page(
        connection: sqlite3.Connection, stream_id: str, position: int | None = None, *, newer: bool = False,
    ) -> ThreadActivityNoticePage:
        sql = "SELECT notice_id, kind, status, message FROM failed_activities WHERE stream_id=?"
        scope: tuple[str | int, ...] = (stream_id,)
        if position is not None:
            sql += " AND position>?" if newer else " AND position<?"
            scope += (position,)
        direction = "ASC" if newer else "DESC"
        rows = connection.execute(f"{sql} ORDER BY position {direction} LIMIT ?", (*scope, NOTICE_PAGE_SIZE + 1)).fetchall()
        more = len(rows) > NOTICE_PAGE_SIZE
        page = rows[:NOTICE_PAGE_SIZE]
        if newer:
            page.reverse()
        return ThreadActivityNoticePage(
            items=[ThreadActivityNotice(notice_id=row[0], kind=row[1], status=row[2], message=row[3])
                   for row in page],
            next_after=page[-1][0] if page and (newer or more) else None,
            previous_before=page[0][0] if page and (more if newer else position is not None) else None,
        )

    def verify(self, thread_id: str, stream_id: str, notice_ids: set[str]) -> set[str]:
        with self._connection() as connection:
            slots = ",".join("?" for _ in notice_ids)
            return {row[0] for row in connection.execute(
                "SELECT a.notice_id FROM failed_activities a JOIN activity_streams s USING (stream_id) "
                f"WHERE s.thread_id=? AND a.stream_id=? AND a.notice_id IN ({slots})",
                (thread_id, stream_id, *notice_ids),
            )}
