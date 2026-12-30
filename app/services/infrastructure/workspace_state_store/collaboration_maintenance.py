"""Workspace 中的团队账本维护进度，只保存待办和续读位置。"""

from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime
from sqlite3 import Connection


class CollaborationMaintenance:
    def __init__(self, connection: Callable[[], Connection]) -> None:
        self._connection = connection

    def register(self, session_id: str) -> None:
        with closing(self._connection()) as connection:
            connection.execute(
                "INSERT INTO collaboration_maintenance(session_id,queued_at) VALUES (?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET dirty=(queued_at IS NOT NULL), "
                "queued_at=COALESCE(queued_at,excluded.queued_at) WHERE queued_at IS NULL OR dirty=0",
                (session_id, datetime.now(UTC).isoformat()),
            )

    def register_expiry(self, session_id: str, deadline: datetime) -> None:
        """在原操作落库前登记最早检查时间。空登记在到期时一并结清。"""
        with closing(self._connection()) as connection:
            connection.execute(
                "INSERT INTO communication_observation_expiry VALUES (?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET due_at=excluded.due_at WHERE excluded.due_at<due_at",
                (session_id, deadline.astimezone(UTC).isoformat()),
            )

    def due_observations(self, now: datetime, *, limit: int = 32) -> tuple[str, ...]:
        with closing(self._connection()) as connection:
            return tuple(row[0] for row in connection.execute(
                "SELECT session_id FROM communication_observation_expiry WHERE due_at<=? "
                "ORDER BY due_at,session_id LIMIT ?", (now.astimezone(UTC).isoformat(), limit),
            ))

    def next_expiry(self) -> datetime | None:
        with closing(self._connection()) as connection:
            row = connection.execute(
                "SELECT due_at FROM communication_observation_expiry ORDER BY due_at,session_id LIMIT 1",
            ).fetchone()
            return datetime.fromisoformat(row[0]) if row else None

    def finish_expiry(self, session_id: str, deadline: datetime | None) -> None:
        """仅在原 Session 写入门内用本次账本复核的期限替换旧值。"""
        with closing(self._connection()) as connection:
            if deadline is None:
                connection.execute("DELETE FROM communication_observation_expiry WHERE session_id=?", (session_id,))
            else:
                connection.execute(
                    "UPDATE communication_observation_expiry SET due_at=? WHERE session_id=?",
                    (deadline.astimezone(UTC).isoformat(), session_id),
                )

    def defer_expiry(self, session_id: str, now: datetime, retry: datetime) -> None:
        """故障离开写入门后仅推迟原到期项，不能覆盖已复核的新期限。"""
        with closing(self._connection()) as connection:
            connection.execute(
                "UPDATE communication_observation_expiry SET due_at=? WHERE session_id=? AND due_at<=?",
                (retry.astimezone(UTC).isoformat(), session_id, now.astimezone(UTC).isoformat()),
            )

    def bootstrap_after(self) -> str | None:
        with closing(self._connection()) as connection:
            row = connection.execute("SELECT after_session FROM collaboration_maintenance_bootstrap").fetchone()
            return None if row is None else row[0]

    def bootstrap_page(self, after: str, nodes: Iterable[str], next_after: str | None) -> None:
        with closing(self._connection()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if next_after is None:
                changed = connection.execute(
                    "DELETE FROM collaboration_maintenance_bootstrap WHERE after_session=?", (after,),
                ).rowcount
            else:
                changed = connection.execute(
                    "UPDATE collaboration_maintenance_bootstrap SET after_session=? WHERE after_session=?",
                    (next_after, after),
                ).rowcount
            if changed:
                now = datetime.now(UTC).isoformat()
                connection.executemany(
                    "INSERT INTO collaboration_maintenance(session_id,queued_at) VALUES (?,?) ON CONFLICT DO NOTHING",
                    ((session_id, now) for session_id in nodes),
                )

    def due(self, limit: int) -> tuple[str, ...]:
        with closing(self._connection()) as connection:
            return tuple(row[0] for row in connection.execute(
                "SELECT session_id FROM collaboration_maintenance WHERE queued_at IS NOT NULL "
                "ORDER BY queued_at,session_id LIMIT ?", (limit,),
            ))

    def position(self, session_id: str) -> int | None:
        with closing(self._connection()) as connection:
            row = connection.execute(
                "SELECT after_revision FROM collaboration_maintenance WHERE session_id=? AND queued_at IS NOT NULL",
                (session_id,),
            ).fetchone()
            return None if row is None else row[0]

    def advance(self, session_id: str, last: int, more: bool, first_retained: int | None) -> None:
        # 同一 Session 准入串行化队列位置与账本写入。新提交可以使已越过的保护失效，
        # 因此完成当前一轮后从最早的受保护版本开始复核。
        with closing(self._connection()) as connection:
            connection.execute(
                """UPDATE collaboration_maintenance SET
                   after_revision=CASE WHEN :more THEN :last
                     ELSE COALESCE(first_retained-1,:retained-1,:last) END,
                   first_retained=CASE WHEN :more THEN COALESCE(first_retained,:retained) END,
                   queued_at=CASE WHEN :more OR dirty THEN :now ELSE NULL END,
                   dirty=CASE WHEN :more THEN dirty ELSE 0 END
                   WHERE session_id=:session_id""",
                {"session_id": session_id, "last": last, "more": more, "retained": first_retained,
                 "now": datetime.now(UTC).isoformat()},
            )

    def forget(self, session_id: str) -> None:
        with closing(self._connection()) as connection:
            connection.execute("DELETE FROM collaboration_maintenance WHERE session_id=?", (session_id,))

    def defer(self, session_id: str) -> None:
        with closing(self._connection()) as connection:
            connection.execute(
                "UPDATE collaboration_maintenance SET queued_at=? WHERE session_id=? AND queued_at IS NOT NULL",
                (datetime.now(UTC).isoformat(), session_id),
            )
