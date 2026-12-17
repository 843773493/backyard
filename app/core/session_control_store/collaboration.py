"""同一 Session 的团队成员资格与退出约束。"""

from __future__ import annotations

import json
import sqlite3
from typing import Literal, cast

from app.core.identifier import validate_thread_id
from app.core.session_control_store.sql import SELECT_COLLABORATION_LEDGER_REVISION
from app.core.session_control_thread_catalog.deletion import committed_delete
from app.core.sqlite_state import load_sql

_COLLABORATION_LEDGER_TABLE_DDL = load_sql(__package__, "migrations/collaboration_ledger.sql")


class CollaborationMixin:
    """团队成员资格随原看板事件提交。"""

    def get_collaboration_ledger_revision(self) -> int:
        """返回 collaboration ledger 当前单调 revision。"""
        self._ensure_open()
        row = self._connection.execute(
            SELECT_COLLABORATION_LEDGER_REVISION
        ).fetchone()
        if row is None:
            raise RuntimeError(
                "collaboration ledger row 缺失（库被外部改动，fail closed）: "
                f"path={self.database_path}"
            )
        return int(row["revision"])

    def team_member_revision(
        self, team_id: str, thread_id: str, *, connection: sqlite3.Connection | None = None,
    ) -> int:
        self._ensure_open()
        row = (connection or self._connection).execute(
            "SELECT CASE WHEN json_extract(b.board_json,'$.coordinator_thread_id')=? THEN 0 "
            "ELSE m.registered_revision END FROM collaboration_boards b "
            "LEFT JOIN collaboration_team_memberships m ON m.team_id=b.team_id AND m.child_thread_id=? "
            "WHERE b.team_id=?", (thread_id, thread_id, team_id),
        ).fetchone()
        if row is None or row[0] is None:
            raise PermissionError("目标或来源 Thread 不具有当前团队成员资格")
        return row[0]

    def list_team_memberships(
        self, *, team_ids: tuple[str, ...] | None = None, include_instructions: bool = False,
    ) -> tuple[dict[str, object], ...]:
        """只投影本团队的当前成员资格。"""
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT q.*, NULL AS delegation_id, 'published' AS state, "
            "json_extract(b.board_json,'$.session_id') AS coordinator_session_id, "
            "json_extract(b.board_json,'$.coordinator_thread_id') AS coordinator_thread_id, "
            "NULL AS admission_state"
            + (", coalesce(json_extract(event.event_json,'$.payload.instructions'), '') AS instructions" if include_instructions else "")
            + " FROM collaboration_team_memberships q "
            "JOIN collaboration_boards b ON b.team_id=q.team_id "
            + ("LEFT JOIN collaboration_events event ON event.ledger_revision=q.registered_revision "
               if include_instructions else "")
            + ("WHERE q.team_id IN (SELECT value FROM json_each(?)) " if team_ids is not None else "")
            + "ORDER BY q.registered_revision",
            (json.dumps(team_ids),) if team_ids is not None else (),
        ).fetchall()
        return tuple(dict(row) for row in rows)

    def _change_team_membership(
        self, connection: sqlite3.Connection, board: dict[str, object], event: dict[str, object],
    ) -> str | None:
        """在原 board CAS 事务里改变资格，并为离开者保留一次撤回投递。"""
        payload = cast(dict[str, object], event["payload"])
        thread_id = cast(str, payload["thread_id"])
        validate_thread_id(thread_id)
        coordinator = board["coordinator_thread_id"]
        if event["actor_thread_id"] != coordinator or thread_id == coordinator:
            raise PermissionError("只有团队协调者可以管理子 Thread 的成员资格")
        if connection.execute(
            "SELECT 1 FROM thread_catalog WHERE thread_id=? AND kind='child'", (thread_id,),
        ).fetchone() is None:
            raise KeyError(f"当前 Session 未发布此子 Thread: {thread_id}")
        current = self.team_membership(thread_id, connection=connection)
        revision = self.get_collaboration_ledger_revision() + 1
        if event["type"] == "member.joined":
            if current is not None:
                raise ValueError(f"Thread 已加入团队: {current['team_id']}")
            connection.execute(
                "INSERT INTO collaboration_team_memberships VALUES (?,?,?,?,?,?)",
                (thread_id, board["team_id"], revision, payload.get("role", "member"),
                 payload.get("work_mode", "write"), event["created_at"]),
            )
            return None
        if current is None or current["team_id"] != board["team_id"]:
            raise ValueError(f"Thread 当前没有此团队的资格: {thread_id}")
        delete_operation_id = payload.get("delete_operation_id")
        if delete_operation_id is None:
            self._check_team_departure(connection, board, thread_id)
        else:
            deletion = committed_delete(self, thread_id)
            if deletion is None or deletion.operation_id != delete_operation_id:
                raise ValueError(f"团队退出事件缺少匹配的已提交 Thread 删除: {thread_id}")
        connection.execute("DELETE FROM collaboration_team_memberships WHERE child_thread_id=?", (thread_id,))
        return thread_id

    def team_membership(
        self, thread_id: str, *, connection: sqlite3.Connection,
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT team_id FROM collaboration_team_memberships WHERE child_thread_id=?",
            (thread_id,),
        ).fetchone()

    @staticmethod
    def team_departure_blockers(
        connection: sqlite3.Connection, board: dict[str, object], *, thread_id: str | None = None,
    ) -> dict[str, tuple[Literal["task", "dispatch"], list[str]]]:
        """成员投影和写入准入使用同一快照，同一任务优先于其未结派发。"""
        tasks = cast(list[dict[str, object]], board["tasks"])
        blockers: dict[str, tuple[Literal["task", "dispatch"], list[str]]] = {}
        for task in tasks:
            assignee = cast(str, task["assignee_thread_id"])
            if thread_id is not None and assignee != thread_id:
                continue
            if (task["status"] in {"queued", "in_progress", "blocked"}
                    or (task["status"] == "failed" and task.get("error") is not None)):
                blockers.setdefault(assignee, ("task", []))[1].append(cast(str, task["task_id"]))
        if thread_id is not None and thread_id in blockers:
            return blockers
        cancelled = {task["task_id"] for task in tasks if task["status"] == "cancelled"}
        rows = connection.execute(
            "SELECT json_extract(wakeup_json,'$.target_thread_id'), json_extract(wakeup_json,'$.metadata.team_task_id') "
            "FROM collaboration_fanouts WHERE state='pending' "
            "AND json_extract(wakeup_json,'$.metadata.team_id')=? "
            "AND json_extract(wakeup_json,'$.metadata.source')='team_task_assignment'"
            + (" AND json_extract(wakeup_json,'$.target_thread_id')=?" if thread_id is not None else ""),
            (board["team_id"], *((thread_id,) if thread_id is not None else ())),
        )
        for assignee, task_id in rows:
            if task_id not in cancelled:
                blockers.setdefault(assignee, ("dispatch", [task_id]))
        return blockers

    @staticmethod
    def _check_team_departure(connection: sqlite3.Connection, board: dict[str, object], thread_id: str) -> None:
        blocker = CollaborationMixin.team_departure_blockers(connection, board, thread_id=thread_id).get(thread_id)
        if blocker:
            kind, ids = blocker
            label = "任务" if kind == "task" else "派发"
            raise ValueError(f"Thread 仍有未结团队{label}: {', '.join(ids)}")
