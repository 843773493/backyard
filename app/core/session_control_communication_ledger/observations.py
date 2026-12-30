"""通信冷观察的持久 owner：冻结请求、唯一页和有界恢复期限。"""

from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.session_control_operation_lease.operation_lease import (
    delete_terminal_leases,
)
from app.core.sqlite_state import load_sql
from app.domain.communication_observation import RemoteObservationError

REMOTE_OBSERVATIONS_DDL = load_sql(__package__, "migrations/remote_observations.sql")
REMOTE_OBSERVATION_PAGES_DDL = load_sql(__package__, "migrations/remote_observation_pages.sql")
REMOTE_OBSERVATION_EXPIRY_DDL = load_sql(__package__, "migrations/idx_remote_observations_expiry.sql")
REMOTE_OBSERVATION_KEY_DDL = load_sql(__package__, "migrations/remote_observation_key.sql")


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class RemoteObservation:
    observation_id: str
    side: str
    request: dict[str, object]
    snapshot: dict[str, object] | None
    result: dict[str, object] | None
    expires_at: str


@dataclass(frozen=True, slots=True)
class RemoteObservationPage:
    observation_id: str
    side: str
    page_identity: str
    page_ordinal: int
    request: dict[str, object]
    result: dict[str, object] | None
    target_result: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class ObservationCursorMaterial:
    root_key: bytes
    generation: bytes


def _record(row: sqlite3.Row) -> RemoteObservation:
    return RemoteObservation(
        row["observation_id"], row["side"], json.loads(row["request_json"]),
        None if row["snapshot_json"] is None else json.loads(row["snapshot_json"]),
        None if row["result_json"] is None else json.loads(row["result_json"]),
        row["expires_at"],
    )


def _page(row: sqlite3.Row) -> RemoteObservationPage:
    return RemoteObservationPage(
        row["observation_id"], row["side"], row["page_identity"], row["page_ordinal"],
        json.loads(row["request_json"]),
        None if row["result_json"] is None else json.loads(row["result_json"]),
        None if row["target_result_json"] is None else json.loads(row["target_result_json"]),
    )


class CommunicationObservationMixin:
    def first_observation_expiry(self) -> datetime | None:
        self._ensure_open()
        row = self._connection.execute(
            "SELECT expires_at FROM remote_observations ORDER BY expires_at LIMIT 1",
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def list_remote_observations(
        self, *, side: str | None = None, thread_id: str | None = None, expired_by: datetime | None = None,
    ) -> tuple[RemoteObservation, ...]:
        self._ensure_open()
        clauses: list[str] = []
        parameters: list[str] = []
        if expired_by is not None:
            clauses.append("expires_at<=?")
            parameters.append(expired_by.astimezone(UTC).isoformat())
        if side is not None:
            clauses.append("side=?")
            parameters.append(side)
        if thread_id is not None:
            clauses.append("(side='source' AND json_extract(request_json, '$.envelope.source.thread_id')=?) OR "
                           "(side='target' AND json_extract(request_json, '$.target.thread_id')=?)")
            parameters.extend((thread_id, thread_id))
        where = " WHERE " + " AND ".join(f"({clause})" for clause in clauses) if clauses else ""
        return tuple(_record(row) for row in self._connection.execute(
            "SELECT * FROM remote_observations" + where + " ORDER BY expires_at,observation_id,side",
            parameters,
        ))

    def list_remote_pages(self, observation_id: str, *, side: str) -> tuple[RemoteObservationPage, ...]:
        self._ensure_open()
        return tuple(_page(row) for row in self._connection.execute(
            "SELECT * FROM remote_observation_pages WHERE observation_id=? AND side=? ORDER BY page_ordinal",
            (observation_id, side),
        ))

    def get_remote_page(self, observation_id: str, *, side: str, page_identity: str) -> RemoteObservationPage:
        self._ensure_open()
        row = self._connection.execute(
            "SELECT * FROM remote_observation_pages WHERE observation_id=? AND side=? AND page_identity=?",
            (observation_id, side, page_identity),
        ).fetchone()
        if row is None:
            raise RemoteObservationError("operation-retry-expired")
        return _page(row)

    def observation_cursor_material(self, *, create: bool = False) -> ObservationCursorMaterial:
        self._ensure_open()
        if create:
            with self._write_transaction() as connection:
                connection.execute("INSERT INTO remote_observation_key VALUES(1,?,?) ON CONFLICT DO NOTHING", (secrets.token_bytes(32), secrets.token_bytes(16)))
        row = self._connection.execute("SELECT root_key,generation FROM remote_observation_key WHERE singleton_id=1").fetchone()
        if row is None:
            raise RemoteObservationError("read-snapshot-expired")
        return ObservationCursorMaterial(bytes(row[0]), bytes(row[1]))

    def rotate_observation_cursor_key(self) -> None:
        """只切换当前派生密钥代次，不改写任何历史观察。"""
        with self._write_transaction() as connection:
            connection.execute(
                "INSERT INTO remote_observation_key VALUES(1,?,?) "
                "ON CONFLICT(singleton_id) DO UPDATE SET generation=excluded.generation",
                (secrets.token_bytes(32), secrets.token_bytes(16)),
            )

    def admit_remote_page(self, observation_id: str, *, side: str, page_identity: str, page_ordinal: int, request: dict[str, object]) -> dict[str, object] | None:
        submitted = canonical_json(request)
        with self._write_transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM remote_observation_pages WHERE side=? AND "
                "(page_identity=? OR (observation_id=? AND page_ordinal=?))",
                (side, page_identity, observation_id, page_ordinal),
            ).fetchall()
            if rows:
                if len(rows) != 1 or (rows[0]["observation_id"], rows[0]["page_identity"], rows[0]["page_ordinal"], rows[0]["request_json"]) != (observation_id, page_identity, page_ordinal, submitted):
                    raise RemoteObservationError("read-snapshot-mismatch")
                return _page(rows[0]).result
            connection.execute(
                "INSERT INTO remote_observation_pages VALUES(?,?,?,?,?,NULL,NULL)",
                (observation_id, side, page_identity, page_ordinal, submitted),
            )
        return None

    def commit_remote_page(self, observation_id: str, *, side: str, page_identity: str, result: dict[str, object], target_result: dict[str, object] | None = None) -> None:
        submitted = canonical_json(result)
        with self._write_transaction() as connection:
            row = connection.execute("SELECT result_json,target_result_json FROM remote_observation_pages WHERE observation_id=? AND side=? AND page_identity=?", (observation_id, side, page_identity)).fetchone()
            if row is None:
                raise RemoteObservationError("operation-retry-expired")
            target_json = canonical_json(target_result) if target_result is not None else row[1]
            if (row[0] is not None and row[0] != submitted) or (row[1] is not None and row[1] != target_json):
                raise RemoteObservationError("read-snapshot-mismatch")
            connection.execute("UPDATE remote_observation_pages SET result_json=?,target_result_json=? WHERE observation_id=? AND side=? AND page_identity=?", (submitted, target_json, observation_id, side, page_identity))

    def get_remote_observation(self, observation_id: str, *, side: str) -> RemoteObservation | None:
        self._ensure_open()
        row = self._connection.execute("SELECT * FROM remote_observations WHERE observation_id=? AND side=?", (observation_id, side)).fetchone()
        return None if row is None else _record(row)

    def admit_remote_observation(self, observation_id: str, *, side: str, request: dict[str, object], expires_at: str) -> RemoteObservation:
        submitted = canonical_json(request)
        expires_at = datetime.fromisoformat(expires_at).astimezone(UTC).isoformat()
        now = datetime.now(UTC).isoformat()
        with self._write_transaction() as connection:
            row = connection.execute("SELECT * FROM remote_observations WHERE observation_id=? AND side=?", (observation_id, side)).fetchone()
            if row is not None:
                if row["request_json"] != submitted or row["expires_at"] != expires_at:
                    raise RemoteObservationError("read-snapshot-mismatch")
                return _record(row)
            connection.execute("INSERT INTO remote_observations VALUES(?,?,?,NULL,NULL,?,?,?)", (observation_id, side, submitted, expires_at, now, now))
        return self.get_remote_observation(observation_id, side=side)

    def commit_remote_observation(self, observation_id: str, *, side: str, snapshot: dict[str, object] | None = None, result: dict[str, object] | None = None) -> RemoteObservation:
        with self._write_transaction() as connection:
            row = connection.execute("SELECT * FROM remote_observations WHERE observation_id=? AND side=?", (observation_id, side)).fetchone()
            if row is None:
                raise RemoteObservationError("operation-retry-expired")
            values = {}
            for name, value in (("snapshot_json", snapshot), ("result_json", result)):
                submitted = canonical_json(value) if value is not None else row[name]
                if row[name] is not None and row[name] != submitted:
                    raise RemoteObservationError("read-snapshot-mismatch")
                values[name] = submitted
            connection.execute("UPDATE remote_observations SET snapshot_json=?,result_json=?,updated_at=? WHERE observation_id=? AND side=?", (values["snapshot_json"], values["result_json"], datetime.now(UTC).isoformat(), observation_id, side))
        return self.get_remote_observation(observation_id, side=side)

    def delete_remote_observation(self, observation_id: str, *, side: str) -> None:
        """同一写事务清理原 observation、级联页和全部关联终态 lease。"""
        with self._write_transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM remote_observations WHERE observation_id=? AND side=?",
                (observation_id, side),
            ).fetchone() is None:
                return
            pages = connection.execute(
                "SELECT page_identity FROM remote_observation_pages WHERE observation_id=? AND side=?",
                (observation_id, side),
            ).fetchall()
            identities = (side + "-observation|" + observation_id, *(side + "-page|" + row["page_identity"] for row in pages))
            delete_terminal_leases(connection, identities, operation_kind="remote_observation")
            connection.execute("DELETE FROM remote_observations WHERE observation_id=? AND side=?", (observation_id, side))
