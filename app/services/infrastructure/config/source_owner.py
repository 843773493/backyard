from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

from app.core.config_migration_guard import require_settled_config_migration
from app.core.filesystem import native_io_path
from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import (
    load_sql,
    sqlite_file_uri,
    utc_now_text,
    validate_sqlite_path_budget,
)
from app.services.infrastructure.config.diagnostics import (
    config_source_projection,
    inspect_config_database,
)
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigSourceJournalRecord,
)

SHARED_USER_WORKSPACE_SOURCE_KEY = "workspace:user"


def shared_workspace_source_key(layer_key: str | None) -> str | None:
    if layer_key == "workspace_mutable_override":
        return SHARED_USER_WORKSPACE_SOURCE_KEY
    if layer_key == "workspace_local_mutable_override":
        return "workspace:user_local"
    if layer_key is not None and layer_key.startswith("source_"):
        return "workspace:" + layer_key
    return None


@dataclass(frozen=True, slots=True)
class SourceFanoutRecord:
    source_key: str
    source_generation: int
    workspace_id: str
    status: str
    layer_revision: int | None
    layer_digest: str | None
    result: str | None
    error: str | None
    updated_at: datetime


class WorkspaceSourceOwner:
    """跨 Workspace 进程共享的用户级 Workspace source owner。

    这个数据库故意不使用 SQLiteProcessOwnership：多个独立 Workspace
    backend 必须能够同时观察同一个用户 JSONC，真正的串行边界由 SQLite 的
    ``BEGIN IMMEDIATE`` 和 source_generation CAS 提供。
    """

    _SCHEMA = load_sql(__package__, "migrations/source_owner.sql")

    _VALID_FANOUT_STATUSES = frozenset(
        {"pending", "applying", "applied", "superseded", "conflict", "failed", "blocked"}
    )
    _TERMINAL_FANOUT_STATUSES = frozenset(
        {"applied", "superseded", "conflict", "failed", "blocked"}
    )

    @staticmethod
    def _has_uri_schema(connection: sqlite3.Connection) -> bool:
        columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(config_source_journal)"))
        return "uri" in columns and "source_path" not in columns

    @classmethod
    def inspect_configuration(cls, path: Path) -> dict[str, object]:
        return inspect_config_database(
            path, partial(config_source_projection, include_fanout=True), recognize=cls._has_uri_schema,
        )

    def __init__(self, *, path: Path) -> None:
        self.path = path.expanduser().resolve()
        validate_sqlite_path_budget(self.path)
        native_io_path(self.path.parent).mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        require_settled_config_migration(self.path)
        connection = sqlite3.connect(
            sqlite_file_uri(self.path), uri=True,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        journal_mode = str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0])
        if journal_mode.lower() != "wal":
            connection.close()
            raise RuntimeError(
                f"Workspace source owner 无法启用 WAL: path={self.path}, mode={journal_mode}"
            )
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    def _initialize(self) -> None:
        with closing(sqlite3.connect(sqlite_file_uri(self.path), uri=True, timeout=5)) as connection:
            connection.execute("BEGIN")
            if self._has_uri_schema(connection):
                return
            if connection.execute("SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone():
                raise ConfigConflictError(
                    "共享配置来源库格式不支持，原件保持不变。旧 source_path 库须停写后使用 "
                    "uv run python -m app.services.infrastructure.config.migrations.source_owner_uri_migration "
                    "准备并核验独立候选。"
                )
            connection.rollback()
            connection.executescript(self._SCHEMA)

    def observe(
        self,
        *,
        uri: str | None,
        presence: str,
        layer_digest: str | None,
        origin: str,
        source_key: str = SHARED_USER_WORKSPACE_SOURCE_KEY,
    ) -> ConfigSourceJournalRecord:
        """记录一次稳定 source 观察；相邻同 digest 观察只返回旧事件。

        只对相邻事件按 digest 去重，因此 ``A -> B -> A`` 必然得到三个
        generation 和三个不同的 fanout 身份。去重只看 ``(presence, digest)``：
        ``source_key`` 已固定该来源身份，其载体（本 owner 承载的用户级 workspace.jsonc）
        不随观察变化，故不再按真实路径去重——真实路径 MUST NOT 持久化。
        """

        if presence not in {"present", "absent"}:
            raise ValueError(f"source owner presence 无效: {presence}")
        if presence == "present" and layer_digest is None:
            raise ValueError("present source owner 观察必须有 layer_digest")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            latest = connection.execute(
                """
                SELECT source_key, source_generation, source_event_id, uri,
                       presence, layer_revision, layer_digest, previous_digest,
                       origin, fanout_id, created_at
                FROM config_source_journal
                WHERE source_key = ?
                ORDER BY source_generation DESC
                LIMIT 1
                """,
                (source_key,),
            ).fetchone()
            latest_digest = (
                str(latest[6]) if latest is not None and latest[6] is not None else None
            )
            if (
                latest is not None
                and str(latest[4]) == presence
                and latest_digest == layer_digest
            ):
                connection.execute("COMMIT")
                return self._journal_from_row(latest)

            owner = connection.execute(
                """
                SELECT next_generation, next_layer_revision
                FROM config_source_owner
                WHERE source_key = ?
                """,
                (source_key,),
            ).fetchone()
            current_generation = int(latest[1]) if latest is not None else 0
            generation = current_generation + 1
            next_layer_revision = (
                int(owner[1]) if owner is not None else 1
            )
            previous_digest = latest_digest
            event_id = f"source-event:{source_key}:{create_uuid_hex()}"
            fanout_id = f"fanout:{source_key}:generation:{generation}:{create_uuid_hex()}"
            now = utc_now_text()
            connection.execute(
                """
                INSERT INTO config_source_journal(
                    source_key, source_generation, source_event_id, uri,
                    presence, layer_revision, layer_digest, previous_digest,
                    origin, fanout_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_key,
                    generation,
                    event_id,
                    uri,
                    presence,
                    next_layer_revision,
                    layer_digest,
                    previous_digest,
                    origin,
                    fanout_id,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO config_source_owner(
                    source_key, next_generation, next_layer_revision
                ) VALUES (?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    next_generation=excluded.next_generation,
                    next_layer_revision=excluded.next_layer_revision
                """,
                (source_key, generation + 1, next_layer_revision + 1),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return self.get(source_key=source_key, source_generation=generation)

    def get(
        self,
        *,
        source_key: str,
        source_generation: int,
    ) -> ConfigSourceJournalRecord:
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT source_key, source_generation, source_event_id, uri,
                       presence, layer_revision, layer_digest, previous_digest,
                       origin, fanout_id, created_at
                FROM config_source_journal
                WHERE source_key = ? AND source_generation = ?
                """,
                (source_key, source_generation),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise RuntimeError(
                "Workspace source owner 提交后无法读取 journal: "
                f"source_key={source_key}, generation={source_generation}"
            )
        return self._journal_from_row(row)

    def list_journal(
        self,
        *,
        source_key: str = SHARED_USER_WORKSPACE_SOURCE_KEY,
        after_generation: int = 0,
        limit: int = 2000,
    ) -> tuple[ConfigSourceJournalRecord, ...]:
        if after_generation < 0 or not 1 <= limit <= 2000:
            raise ValueError("source owner journal 分页参数无效")
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT source_key, source_generation, source_event_id, uri,
                       presence, layer_revision, layer_digest, previous_digest,
                       origin, fanout_id, created_at
                FROM config_source_journal
                WHERE source_key = ? AND source_generation > ?
                ORDER BY source_generation ASC
                LIMIT ?
                """,
                (source_key, after_generation, limit),
            ).fetchall()
        finally:
            connection.close()
        return tuple(self._journal_from_row(row) for row in rows)

    def high_water_mark(
        self,
        *,
        source_key: str = SHARED_USER_WORKSPACE_SOURCE_KEY,
    ) -> int:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT next_generation FROM config_source_owner WHERE source_key = ?",
                (source_key,),
            ).fetchone()
        finally:
            connection.close()
        return int(row[0]) - 1 if row is not None else 0

    def prepare_fanout(
        self,
        *,
        workspace_id: str,
        source_key: str = SHARED_USER_WORKSPACE_SOURCE_KEY,
        after_generation: int = 0,
        limit: int = 2000,
    ) -> tuple[ConfigSourceJournalRecord, ...]:
        if not workspace_id.strip() or after_generation < 0:
            raise ValueError("source owner fanout workspace 或 high-water 无效")
        records = self.list_journal(
            source_key=source_key,
            after_generation=after_generation,
            limit=limit,
        )
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            for record in records:
                connection.execute(
                    """
                    INSERT INTO config_source_fanout(
                        source_key, source_generation, workspace_id, status,
                        updated_at
                    ) VALUES (?, ?, ?, 'pending', ?)
                    ON CONFLICT(source_key, source_generation, workspace_id)
                    DO NOTHING
                    """,
                    (
                        record.source_key,
                        record.source_generation,
                        workspace_id,
                        utc_now_text(),
                    ),
                )
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return records

    def record_fanout(
        self,
        *,
        source_key: str = SHARED_USER_WORKSPACE_SOURCE_KEY,
        source_generation: int,
        workspace_id: str,
        status: str,
        layer_revision: int | None = None,
        layer_digest: str | None = None,
        result: str | None = None,
        error: str | None = None,
    ) -> SourceFanoutRecord:
        if not workspace_id.strip() or status not in self._VALID_FANOUT_STATUSES:
            raise ValueError("source owner fanout 状态或工作区无效")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                """
                SELECT 1 FROM config_source_journal
                WHERE source_key = ? AND source_generation = ?
                """,
                (source_key, source_generation),
            ).fetchone() is None:
                raise ConfigConflictError("source owner fanout journal 不存在")
            existing = connection.execute(
                """
                SELECT status, result FROM config_source_fanout
                WHERE source_key = ? AND source_generation = ? AND workspace_id = ?
                """,
                (source_key, source_generation, workspace_id),
            ).fetchone()
            if (
                existing is not None
                and ((existing[0] in self._TERMINAL_FANOUT_STATUSES and existing[0] != status)
                     or (existing[0] == "applying" and existing[1] == "restart_required" and status == "superseded"))
            ):
                # 旧 generation 的冲突/失败结果属于不可覆盖的证据；后续
                # generation 追赶时只补齐缺失记录，不能把它伪装成成功。
                connection.execute("COMMIT")
                return self.get_fanout(
                    source_key=source_key,
                    source_generation=source_generation,
                    workspace_id=workspace_id,
                )
            connection.execute(
                """
                INSERT INTO config_source_fanout(
                    source_key, source_generation, workspace_id, status,
                    layer_revision, layer_digest, result, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_key, source_generation, workspace_id) DO UPDATE SET
                    status=excluded.status,
                    layer_revision=excluded.layer_revision,
                    layer_digest=excluded.layer_digest,
                    result=excluded.result,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    source_key,
                    source_generation,
                    workspace_id,
                    status,
                    layer_revision,
                    layer_digest,
                    result,
                    error,
                    utc_now_text(),
                ),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return self.get_fanout(
            source_key=source_key,
            source_generation=source_generation,
            workspace_id=workspace_id,
        )

    def get_fanout(
        self,
        *,
        source_key: str,
        source_generation: int,
        workspace_id: str,
    ) -> SourceFanoutRecord:
        record = self._optional_fanout(
            source_key=source_key,
            source_generation=source_generation,
            workspace_id=workspace_id,
        )
        if record is None:
            raise RuntimeError("source owner fanout 提交后无法读取")
        return record

    @staticmethod
    def plan_superseded_deliveries(
        connection: sqlite3.Connection, workspace: sqlite3.Connection, workspace_id: str,
    ) -> tuple[tuple[str, int, str], ...]:
        """只结算已被同一 Workspace 的 active 与已应用回执共同取代的失败或待重启投递。"""
        active = workspace.execute(
            "SELECT source_baseline_json FROM config_active_snapshot WHERE config_domain='workspace' AND state='active'"
        ).fetchone()
        if active is None:
            return ()
        pending = [json.loads(row[0]) for row in workspace.execute(
            "SELECT source_baseline_json FROM config_pending_candidate WHERE config_domain='workspace' "
            "AND state NOT IN ('active','discarded','rejected')"
        )]
        settlements = []
        for layer_key, detail in json.loads(active[0]).items():
            source_key = shared_workspace_source_key(layer_key)
            if source_key is None or not isinstance(detail, dict) or type(generation := detail.get("source_generation")) is not int:
                continue
            protected = {layer["source_generation"] for candidate in pending
                         if isinstance(layer := candidate.get(layer_key), dict) and "source_generation" in layer}
            for (older,) in connection.execute(
                """
                SELECT old.source_generation
                FROM config_source_fanout AS old
                JOIN config_source_journal AS journal
                  ON journal.source_key=old.source_key AND journal.source_generation=old.source_generation
                JOIN config_source_fanout AS applied
                  ON applied.source_key=old.source_key AND applied.workspace_id=old.workspace_id
                 AND applied.source_generation=? AND applied.status='applied'
                JOIN config_source_journal AS active_source
                  ON active_source.source_key=applied.source_key AND active_source.source_generation=applied.source_generation
                WHERE old.source_key=? AND old.workspace_id=? AND old.source_generation < applied.source_generation
                  AND (old.status='applying' AND old.result='restart_required'
                       OR old.status='failed' AND old.result='failed')
                  AND old.layer_digest IS journal.layer_digest
                  AND applied.layer_revision=? AND applied.layer_digest IS ?
                  AND applied.layer_digest IS active_source.layer_digest AND active_source.presence=?
                ORDER BY old.source_generation
                """,
                (generation, source_key, workspace_id, detail.get("layer_revision"),
                 detail.get("layer_digest"), detail.get("presence")),
            ):
                if older not in protected:
                    settlements.append((source_key, older, workspace_id))
        return tuple(settlements)

    @staticmethod
    def apply_superseded_deliveries(
        connection: sqlite3.Connection, settlements: tuple[tuple[str, int, str], ...],
    ) -> None:
        result = connection.executemany(
            "UPDATE config_source_fanout SET status='superseded',result=CASE WHEN status='failed' THEN result ELSE 'superseded' END,"
            "updated_at=CASE WHEN status='failed' THEN updated_at ELSE ? END "
            "WHERE source_key=? AND source_generation=? AND workspace_id=? "
            "AND (status='applying' AND result='restart_required' OR status='failed' AND result='failed')",
            [(utc_now_text(), key, generation, workspace_id) for key, generation, workspace_id in settlements],
        )
        if result.rowcount != len(settlements):
            raise ConfigConflictError("待结算配置来源已变化")

    def settle_superseded_deliveries(self, workspace: sqlite3.Connection, workspace_id: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self.apply_superseded_deliveries(connection, self.plan_superseded_deliveries(connection, workspace, workspace_id))

    def list_fanout(self, *, source_generation: int, source_key: str = SHARED_USER_WORKSPACE_SOURCE_KEY) -> tuple[SourceFanoutRecord, ...]:
        """历史消费者缺本代报告时明确未知；不据 Gateway 登记补造待应用成员。"""
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT observed.source_key, ?, observed.workspace_id,
                       COALESCE(current.status, 'unobserved'), current.layer_revision,
                       current.layer_digest, current.result, current.error,
                       COALESCE(current.updated_at, observed.updated_at)
                FROM (
                    SELECT source_key, workspace_id, MAX(updated_at) AS updated_at
                    FROM config_source_fanout WHERE source_key = ? GROUP BY source_key, workspace_id
                ) AS observed
                LEFT JOIN config_source_fanout AS current
                  ON current.source_key = observed.source_key AND current.workspace_id = observed.workspace_id
                 AND current.source_generation = ?
                ORDER BY observed.workspace_id
                """,
                (source_generation, source_key, source_generation),
            ).fetchall()
        finally:
            connection.close()
        return tuple(self._fanout_from_row(row) for row in rows)

    def _optional_fanout(
        self,
        *,
        source_key: str,
        source_generation: int,
        workspace_id: str,
    ) -> SourceFanoutRecord | None:
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT source_key, source_generation, workspace_id, status,
                       layer_revision, layer_digest, result, error, updated_at
                FROM config_source_fanout
                WHERE source_key = ? AND source_generation = ? AND workspace_id = ?
                """,
                (source_key, source_generation, workspace_id),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        return self._fanout_from_row(row)

    @staticmethod
    def _fanout_from_row(row: sqlite3.Row) -> SourceFanoutRecord:
        return SourceFanoutRecord(
            source_key=str(row[0]),
            source_generation=int(row[1]),
            workspace_id=str(row[2]),
            status=str(row[3]),
            layer_revision=int(row[4]) if row[4] is not None else None,
            layer_digest=str(row[5]) if row[5] is not None else None,
            result=str(row[6]) if row[6] is not None else None,
            error=str(row[7]) if row[7] is not None else None,
            updated_at=datetime.fromisoformat(str(row[8])),
        )

    @staticmethod
    def _journal_from_row(row: sqlite3.Row) -> ConfigSourceJournalRecord:
        return ConfigSourceJournalRecord(
            source_key=str(row[0]),
            source_generation=int(row[1]),
            source_event_id=str(row[2]),
            uri=str(row[3]) if row[3] is not None else None,
            presence=str(row[4]),  # type: ignore[arg-type]
            layer_revision=int(row[5]),
            layer_digest=str(row[6]) if row[6] is not None else None,
            previous_digest=str(row[7]) if row[7] is not None else None,
            origin=str(row[8]),
            fanout_id=str(row[9]),
            created_at=datetime.fromisoformat(str(row[10])),
        )

    def close(self) -> None:
        """保持与其他状态 owner 一致的生命周期接口；本类不持有连接。"""

        return
