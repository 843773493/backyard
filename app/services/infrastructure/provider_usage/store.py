"""按 Gateway 分区的 Workspace 计量库。一个事务同时发布明细、日分组与交接修订。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from app.core.sqlite_state import SQLiteStateDatabase, load_sql

from .models import UsageAttempt, UsageDimensions, UsageGroup, UsageMetrics

_MIGRATIONS: Annotated[
    tuple[str, ...],
    "backyard.version:workspace-provider-usage.sqlite",
    "backyard.contract-files:migrations/*.sql",
] = ("migrations/001.sql",)
SCHEMA_VERSION = len(_MIGRATIONS)
DETAIL_LIMIT = 10_000


def _path(root: Path) -> Path:
    return root / ".bkyd" / "usage" / "provider-usage.sqlite"


def _scripts() -> tuple[str, ...]:
    return tuple(load_sql(__package__, name) for name in _MIGRATIONS)


def preview_schema_version(root: Path) -> int | None:
    return SQLiteStateDatabase.preview_upgrade(_path(root), _scripts())


class UsageStore:
    def __init__(self, root: Path, workspace_id: str, gateway_id: str):
        self.gateway_id = gateway_id
        self.open_id = uuid4().hex
        self.db = SQLiteStateDatabase(
            path=_path(root), schema_version=SCHEMA_VERSION, migrations=_scripts()
        )
        try:
            with self.transaction() as db:
                now = datetime.now(UTC).isoformat()
                db.execute(
                    "INSERT OR IGNORE INTO usage_source(gateway_id,workspace_id,generation,started_at) VALUES(?,?,?,?)",
                    (gateway_id, workspace_id, uuid4().hex, now),
                )
                state = self._state(db)
                if state["workspace_id"] != workspace_id:
                    raise ValueError("计量库工作区身份冲突")
                if state["open_since"]:
                    self._gap(db, state["open_since"], now, "unclean_shutdown")
                db.execute(
                    "UPDATE usage_source SET open_since=?, open_epoch=open_epoch+1 WHERE gateway_id=?",
                    (now, gateway_id),
                )
                self._prune(db)
        except BaseException:
            self.db.close()
            raise

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with closing(self.db.connection()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _state(self, db: sqlite3.Connection) -> sqlite3.Row:
        return db.execute(
            "SELECT * FROM usage_source WHERE gateway_id=?", (self.gateway_id,)
        ).fetchone()

    def _gap(self, db: sqlite3.Connection, since: str, until: str, reason: str) -> None:
        db.execute(
            "INSERT OR IGNORE INTO usage_gaps VALUES(?,?,?,?)",
            (self.gateway_id, since, until, reason),
        )
        db.execute(
            "UPDATE usage_source SET has_gap=1 WHERE gateway_id=?", (self.gateway_id,)
        )

    def _prune(self, db: sqlite3.Connection) -> None:
        threshold = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        tail = db.execute(
            "SELECT started_at,attempt_id FROM usage_attempt WHERE gateway_id=? "
            "ORDER BY started_at DESC,attempt_id DESC LIMIT 1 OFFSET ?",
            (self.gateway_id, DETAIL_LIMIT),
        ).fetchone()
        if tail and tail[0] >= threshold:
            bound = tuple(tail)
        else:
            bound = (threshold, "")
        db.execute(
            "DELETE FROM usage_attempt WHERE gateway_id=? AND (started_at,attempt_id)<=(?,?)",
            (self.gateway_id, *bound),
        )
        db.execute(
            "UPDATE usage_source SET retired_before=max(retired_before,?) WHERE gateway_id=?",
            ("|".join(bound), self.gateway_id),
        )

    def commit(
        self, attempts: Sequence[UsageAttempt], *, gap_since: str | None = None
    ) -> None:
        with self.transaction() as db:
            state = self._state(db)
            if gap_since:
                self._gap(
                    db, gap_since, datetime.now(UTC).isoformat(), "collection_failure"
                )
            revision = state["revision"]
            groups: dict[tuple[str, str, str, str], UsageMetrics] = {}
            for row in attempts:
                existing = db.execute(
                    "SELECT value FROM usage_attempt WHERE gateway_id=? AND attempt_id=?",
                    (self.gateway_id, row.attempt_id),
                ).fetchone()
                previous = (
                    UsageAttempt.model_validate_json(existing[0]) if existing else None
                )
                if previous:
                    row = _supplement(previous, row)
                    if row == previous:
                        continue
                elif f"{row.started_at}|{row.attempt_id}" <= state["retired_before"]:
                    continue
                db.execute(
                    "INSERT OR REPLACE INTO usage_attempt VALUES(?,?,?,?)",
                    (
                        self.gateway_id,
                        row.attempt_id,
                        row.started_at,
                        row.model_dump_json(),
                    ),
                )
                dimension = UsageDimensions.model_validate(
                    row.model_dump(include=set(UsageDimensions.model_fields))
                )
                key = (
                    self.gateway_id,
                    row.started_at[:10],
                    row.provider_id,
                    dimension.model_dump_json(),
                )
                if key not in groups:
                    stored = db.execute(
                        "SELECT metrics FROM usage_daily WHERE gateway_id=? AND day=? AND provider_id=? AND dimension=?",
                        key,
                    ).fetchone()
                    groups[key] = (
                        UsageMetrics.model_validate_json(stored[0])
                        if stored
                        else UsageMetrics()
                    )
                if previous:
                    groups[key].merge(UsageMetrics.from_attempt(previous), sign=-1)
                groups[key].merge(UsageMetrics.from_attempt(row))
            for key, metrics in groups.items():
                revision += 1
                db.execute(
                    "INSERT OR REPLACE INTO usage_daily VALUES(?,?,?,?,?,?)",
                    (*key, revision, metrics.model_dump_json()),
                )
            if groups:
                db.execute(
                    "UPDATE usage_source SET revision=? WHERE gateway_id=?",
                    (revision, self.gateway_id),
                )
                self._prune(db)

    def page(self, *, closed: bool = False, limit: int = 128) -> dict[str, object]:
        with self.transaction(write=False) as db:
            state = self._state(db)
            after = state["acknowledged"]
            groups = [
                UsageGroup(
                    **UsageDimensions.model_validate_json(
                        row["dimension"]
                    ).model_dump(),
                    day=row["day"],
                    revision=row["revision"],
                    metrics=UsageMetrics.model_validate_json(row["metrics"]),
                )
                for row in db.execute(
                    "SELECT * FROM usage_daily WHERE gateway_id=? AND revision>? ORDER BY revision LIMIT ?",
                    (self.gateway_id, after, limit),
                )
            ]
            revision = groups[-1].revision if groups else after
            return {
                "gateway_id": self.gateway_id,
                "generation": state["generation"],
                "open_epoch": state["open_epoch"],
                "open_id": self.open_id,
                "after_revision": after,
                "revision": revision,
                "latest_revision": state["revision"],
                "started_at": state["started_at"],
                "has_gap": bool(state["has_gap"]),
                "closed": closed and revision == state["revision"],
                "groups": [group.model_dump() for group in groups],
            }

    def acknowledge(self, revision: int) -> None:
        with self.transaction() as db:
            if not db.execute(
                "UPDATE usage_source SET acknowledged=? WHERE gateway_id=? AND acknowledged<=? AND revision>=?",
                (revision, self.gateway_id, revision, revision),
            ).rowcount:
                raise ValueError("Gateway 确认修订越界")

    def close(self, *, clean: bool = True) -> None:
        try:
            if clean:
                with self.transaction() as db:
                    db.execute(
                        "UPDATE usage_source SET open_since=NULL WHERE gateway_id=?",
                        (self.gateway_id,),
                    )
        finally:
            self.db.close()

    def details(
        self,
        *,
        start_day: str,
        end_day: str,
        provider_id: str | None = None,
        provider_source: str | None = None,
        model: str | None = None,
        purpose: str | None = None,
        credential_ref: str | None = None,
        credential_version: str | None = None,
        before: tuple[str, str] | None = None,
        limit: int = 100,
    ) -> list[UsageAttempt]:
        where = ["gateway_id=?", "started_at>=?", "started_at<?"]
        args: list[object] = [self.gateway_id, start_day, end_day + "Z"]
        if before:
            where.append("(started_at,attempt_id)<(?,?)")
            args.extend(before)
        for field, value in (
            ("provider_id", provider_id),
            ("provider_source", provider_source),
            ("model", model),
            ("purpose", purpose),
            ("credential_ref", credential_ref),
            ("credential_version", credential_version),
        ):
            if value is not None:
                where.append(f"json_extract(value,'$.{field}') IS ?")
                args.append(value or None)
        cutoff = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        with closing(self.db.connection()) as db:
            return [
                UsageAttempt.model_validate_json(row[0])
                for row in db.execute(
                    f"SELECT value FROM usage_attempt WHERE {' AND '.join(where)} AND started_at>=? ORDER BY started_at DESC,attempt_id DESC LIMIT ?",
                    (*args, cutoff, limit),
                )
            ]

    def diagnostics(
        self, *, gateway_id: str, session_id: str, thread_id: str,
        attempt_id: str | None, start: datetime | None, end: datetime | None,
    ) -> dict:
        """只读当前 Thread 已结算的计量，禁止从原始请求日志补齐缺失指标。"""
        if gateway_id != self.gateway_id:
            raise PermissionError("计量查询的 Gateway 与工作区不匹配")
        now = datetime.now(UTC)
        end = end.astimezone(UTC) if end else now
        start = start.astimezone(UTC) if start else end - timedelta(hours=1)
        if not now - timedelta(days=30) <= start < end <= now or end - start > timedelta(days=1):
            raise ValueError("诊断范围须在最近 30 天内且不超过 24 小时")
        query = """
            SELECT value FROM usage_attempt
            WHERE gateway_id=? AND started_at>=? AND started_at<?
              AND json_extract(value, '$.session_id')=?
              AND json_extract(value, '$.thread_id')=?
        """
        args = [gateway_id, start.isoformat(), end.isoformat(), session_id, thread_id]
        if attempt_id:
            query += " AND attempt_id=?"
            args.append(attempt_id)
        with closing(self.db.connection()) as db:
            rows = db.execute(query + " ORDER BY started_at DESC,attempt_id DESC LIMIT 21", args).fetchall()
        items = []
        for raw in rows[:20]:
            row = UsageAttempt.model_validate_json(raw[0])
            items.append({
                "attempt_id": row.attempt_id, "started_at": row.started_at,
                "status": row.status, "error_kind": row.error_kind,
                "elapsed_ms": row.elapsed_ms, "retry": row.retry, "fallback": row.fallback,
                "quantities": {key: row.quantities.get(key) for key in (
                    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                )},
            })
        return {"start": start.isoformat(), "end": end.isoformat(), "items": items, "more": len(rows) > 20}

    def model_tests(self, *, provider_id: str, model_id: str) -> list[UsageAttempt]:
        with closing(self.db.connection()) as db:
            return [
                UsageAttempt.model_validate_json(row[0])
                for row in db.execute(
                    """
                WITH attempts AS (
                    SELECT value,started_at,json_extract(value,'$.operation_id') AS op FROM usage_attempt
                    WHERE gateway_id=? AND started_at>=? AND json_extract(value,'$.purpose')='model_test'
                    AND json_extract(value,'$.provider_id')=? AND json_extract(value,'$.model_id')=?
                )
                SELECT value FROM attempts WHERE op IN (
                    SELECT op FROM attempts WHERE op IS NOT NULL GROUP BY op ORDER BY max(started_at) DESC LIMIT 5
                ) ORDER BY started_at DESC""",
                    (
                        self.gateway_id,
                        (datetime.now(UTC) - timedelta(days=30)).isoformat(),
                        provider_id,
                        model_id,
                    ),
                )
            ]


def _supplement(previous: UsageAttempt, row: UsageAttempt) -> UsageAttempt:
    updates = {}
    for name in UsageAttempt.model_fields:
        old, new = getattr(previous, name), getattr(row, name)
        if isinstance(old, dict):
            if any(old[key] != new[key] for key in old.keys() & new.keys()):
                raise ValueError(f"计量尝试重复结算冲突: {name}")
            updates[name] = old | new
        elif old is None or (name == "status" and old in {"pending", "unknown"}):
            updates[name] = new
        elif new is not None and new != old:
            raise ValueError(f"计量尝试重复结算冲突: {name}")
    return previous.model_copy(update=updates)
