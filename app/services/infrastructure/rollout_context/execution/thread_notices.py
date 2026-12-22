"""沿 Thread rollout 事务保存用户已确认的提示身份。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING

from app.domain.itemized.enums import ControlOutcome
from app.schemas.internal_v2.thread_notices import ThreadNoticeState
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    read_terminal_result,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.execution.store import (
        RolloutExecutionStore,
    )
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


class ThreadNoticeStore:
    def __init__(self, storage: RolloutStorage, executions: RolloutExecutionStore) -> None:
        self._storage = storage
        self._executions = executions

    @staticmethod
    def _snapshot(
        connection: sqlite3.Connection, session_id: str, thread_id: str, notice_ids: Sequence[str],
    ) -> ThreadNoticeState:
        placeholders = ",".join("?" for _ in notice_ids)
        rows = connection.execute(
            "SELECT acknowledgements.notice_id, state.revision "
            "FROM (SELECT COALESCE(MAX(revision), 0) AS revision FROM thread_notice_acknowledgements) AS state "
            f"LEFT JOIN thread_notice_acknowledgements AS acknowledgements ON notice_id IN ({placeholders}) "
            "ORDER BY acknowledgements.notice_id",
            tuple(notice_ids),
        ).fetchall()
        return ThreadNoticeState(session_id=session_id, thread_id=thread_id, revision=rows[0][1],
                                 covered_ids=list(dict.fromkeys(notice_ids)),
                                 acknowledged_ids=[row[0] for row in rows if row[0] is not None])

    def snapshot(self, session_id: str, thread_id: str, notice_ids: Sequence[str]) -> ThreadNoticeState:
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                version = self._storage._deferred_rollout_version(connection)
                if version not in {40, 41}:
                    return self._snapshot(connection, session_id, thread_id, notice_ids)
        except RolloutNotMaterializedError:
            pass
        # v42 才引入确认表，未建库和更早的支持版本都没有已确认提示。
        return ThreadNoticeState(session_id=session_id, thread_id=thread_id, revision=0, acknowledged_ids=[], covered_ids=list(dict.fromkeys(notice_ids)))

    def failed_executions(self, session_id: str, thread_id: str, ids: set[str]) -> set[str]:
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                failed = set()
                for notice_id in ids:
                    execution_id = notice_id.removeprefix("execution:")
                    try:
                        admission = self._executions.execution_admission(
                            session_id, thread_id=thread_id, execution_id=execution_id, writer_connection=connection,
                        )
                    except KeyError:
                        continue
                    terminal = read_terminal_result(connection, execution_id=execution_id, turn_id=admission.turn_id)
                    if terminal is not None and (
                        terminal.outcome in {ControlOutcome.FAILED, ControlOutcome.EXECUTION_LOST}
                        or terminal.failure is not None
                    ):
                        failed.add(notice_id)
                return failed
        except RolloutNotMaterializedError:
            return set()

    def acknowledge(self, session_id: str, thread_id: str, notice_ids: Sequence[str], accepted: set[str]) -> ThreadNoticeState:
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                "INSERT INTO thread_notice_acknowledgements(notice_id) VALUES (?) ON CONFLICT(notice_id) DO NOTHING",
                ((notice_id,) for notice_id in sorted(accepted)),
            )
            state = self._snapshot(connection, session_id, thread_id, notice_ids)
            self._storage._commit_connection(connection)
            return state
