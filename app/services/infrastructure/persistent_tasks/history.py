"""完整历史任务的逐页结算，复用工作区任务运行的 SQLite 事务。"""

from __future__ import annotations

from contextlib import AbstractContextManager, closing
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection

from app.schemas.internal_v2.history_evidence import (
    HistoryEvidencePage,
    HistorySourceDirectoryPage,
)
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskRunDTO,
    TaskHistoryScopeDTO,
)
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore


class HistoryRunSupersededError(ValueError):
    """原任务控制或运行阶段已变更。"""


@dataclass(frozen=True, slots=True)
class HistoryDirectoryPosition:
    target_index: int
    cursor: str | None
    gap: str | None


@dataclass(frozen=True, slots=True)
class HistorySourcePosition:
    target_index: int
    thread_uri: str
    boundary: str | None
    cursor: str | None
    batch_key: str | None
    accepted_pages: int
    summary: str | None
    gap: str | None
    invalidated: bool


class TaskHistoryState:
    _store: WorkspaceStateStore

    def _transaction(self) -> AbstractContextManager[Connection]:
        raise NotImplementedError

    @staticmethod
    def _require_history_run(connection: Connection, run: PersistentTaskRunDTO) -> None:
        present = connection.execute(
            "SELECT 1 FROM persistent_task_runs r JOIN persistent_tasks t USING (task_id) "
            "WHERE r.run_id=? AND r.phase='checking' AND r.task_revision=t.revision "
            "AND (t.lifecycle='active' OR r.check_only=1)", (run.run_id,),
        ).fetchone()
        if present is None:
            raise HistoryRunSupersededError("完整历史任务运行已失去接受资格")

    def history_window(self, run: PersistentTaskRunDTO, scope: TaskHistoryScopeDTO) -> tuple[datetime, datetime]:
        with self._transaction() as connection:
            self._require_history_run(connection, run)
            row = connection.execute(
                "SELECT start_utc,end_utc FROM persistent_task_history_runs WHERE run_id=?", (run.run_id,),
            ).fetchone()
            if row is not None:
                return datetime.fromisoformat(row[0]), datetime.fromisoformat(row[1])
            start, end = scope.window(run.scheduled_for or run.created_at)
            connection.execute(
                "INSERT INTO persistent_task_history_runs VALUES (?,?,?)",
                (run.run_id, start.isoformat(), end.isoformat()),
            )
            connection.executemany(
                "INSERT INTO persistent_task_history_directories(run_id,target_index) VALUES (?,?)",
                ((run.run_id, index) for index in range(len(scope.targets))),
            )
            return start, end

    def history_directory_pending(self, run_id: str) -> HistoryDirectoryPosition | None:
        with closing(self._store.connection()) as connection:
            row = connection.execute(
                "SELECT target_index,cursor,gap FROM persistent_task_history_directories "
                "WHERE run_id=? AND complete=0 ORDER BY target_index LIMIT 1", (run_id,),
            ).fetchone()
        return HistoryDirectoryPosition(*row) if row else None

    def accept_history_directory(
        self, run: PersistentTaskRunDTO, position: HistoryDirectoryPosition,
        *, page: HistorySourceDirectoryPage | None = None, gap: str | None = None,
    ) -> None:
        next_cursor = page.next_cursor if page is not None else None
        with self._transaction() as connection:
            self._require_history_run(connection, run)
            changed = connection.execute(
                "UPDATE persistent_task_history_directories SET cursor=?,complete=?,gap=? "
                "WHERE run_id=? AND target_index=? AND complete=0 AND cursor IS ?",
                (next_cursor, next_cursor is None, gap, run.run_id, position.target_index, position.cursor),
            ).rowcount
            if changed != 1:
                raise HistoryRunSupersededError("完整历史目录续点已变化")
            if page is not None:
                connection.executemany(
                    "INSERT INTO persistent_task_history_sources(run_id,target_index,thread_uri) VALUES (?,?,?)",
                    ((run.run_id, position.target_index, uri) for uri in page.thread_uris),
                )

    def history_source_pending(self, run_id: str) -> HistorySourcePosition | None:
        with closing(self._store.connection()) as connection:
            row = connection.execute(
                "SELECT target_index,thread_uri,boundary,cursor,batch_key,accepted_pages,summary,gap,invalidated "
                "FROM persistent_task_history_sources INDEXED BY persistent_task_history_pending "
                "WHERE run_id=? AND complete=0 ORDER BY target_index,thread_uri LIMIT 1", (run_id,),
            ).fetchone()
        return HistorySourcePosition(*row) if row else None

    def freeze_history_page(
        self, run: PersistentTaskRunDTO, source: HistorySourcePosition, boundary: str, batch_key: str | None,
    ) -> None:
        with self._transaction() as connection:
            self._require_history_run(connection, run)
            changed = connection.execute(
                "UPDATE persistent_task_history_sources SET boundary=?,batch_key=? "
                "WHERE run_id=? AND target_index=? AND thread_uri=? AND boundary IS ? AND batch_key IS ? "
                "AND cursor IS ? AND accepted_pages=? AND complete=0",
                (boundary, batch_key, run.run_id, source.target_index, source.thread_uri, source.boundary,
                 source.batch_key, source.cursor, source.accepted_pages),
            ).rowcount
            if changed != 1:
                raise HistoryRunSupersededError("完整历史来源冻结状态已变化")

    def accept_history_page(
        self, run: PersistentTaskRunDTO, source: HistorySourcePosition, page: HistoryEvidencePage,
        *, batch_key: str | None, summary: str | None, gap: str | None,
    ) -> None:
        with self._transaction() as connection:
            self._require_history_run(connection, run)
            changed = connection.execute(
                "UPDATE persistent_task_history_sources SET cursor=?,batch_key=NULL,complete=?,summary=?,gap=?,"
                "accepted_pages=accepted_pages+1 WHERE run_id=? AND target_index=? AND thread_uri=? "
                "AND boundary=? AND cursor IS ? AND batch_key IS ? AND accepted_pages=? AND complete=0",
                (page.next_cursor, page.next_cursor is None, summary, gap, run.run_id, source.target_index,
                 source.thread_uri, page.boundary, source.cursor, batch_key, source.accepted_pages),
            ).rowcount
            if changed != 1:
                raise HistoryRunSupersededError("完整历史来源续点已变化")

    def invalidate_history_source(self, run: PersistentTaskRunDTO, source: HistorySourcePosition, gap: str) -> None:
        with self._transaction() as connection:
            self._require_history_run(connection, run)
            self._invalidate_history_source(connection, run.run_id, source, gap)

    @staticmethod
    def _invalidate_history_source(connection: Connection, run_id: str, source: HistorySourcePosition, gap: str) -> None:
        connection.execute(
            "UPDATE persistent_task_history_sources SET complete=1,invalidated=1,batch_key=NULL,summary=NULL,gap=? "
            "WHERE run_id=? AND target_index=? AND thread_uri=?",
            (gap, run_id, source.target_index, source.thread_uri),
        )

    def history_sources(self, run_id: str) -> list[HistorySourcePosition]:
        with closing(self._store.connection()) as connection:
            return [HistorySourcePosition(*row) for row in connection.execute(
                "SELECT target_index,thread_uri,boundary,cursor,batch_key,accepted_pages,summary,gap,invalidated "
                "FROM persistent_task_history_sources WHERE run_id=? ORDER BY target_index,thread_uri",
                (run_id,),
            )]

    def history_directory_gaps(self, run_id: str) -> list[HistoryDirectoryPosition]:
        with closing(self._store.connection()) as connection:
            return [HistoryDirectoryPosition(*row) for row in connection.execute(
                "SELECT target_index,cursor,gap FROM persistent_task_history_directories "
                "WHERE run_id=? AND gap IS NOT NULL ORDER BY target_index", (run_id,),
            )]

    def reopen_history_delivery(self, run: PersistentTaskRunDTO, lost: list[tuple[HistorySourcePosition, str]]) -> None:
        """调用方已沿原动作身份核实尚未投递。"""
        with self._transaction() as connection:
            changed = connection.execute(
                "UPDATE persistent_task_runs SET phase='checking',decision_json=NULL WHERE run_id=? AND phase='delivering'",
                (run.run_id,),
            ).rowcount
            if changed != 1:
                raise HistoryRunSupersededError("完整历史报告的投递状态已变化")
            self._require_history_run(connection, run)
            for source, reason in lost:
                self._invalidate_history_source(connection, run.run_id, source, reason)
