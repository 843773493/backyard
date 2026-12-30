"""Workspace 控制面 SQLite 状态库的装配点与 lifecycle/config-kv 方法族。

WorkspaceStateStore 组合 workspace activity、config event、config source 以及同包内
apply / snapshot / restart 各族 mixin；本模块显式加载 migrations/ 迁移、
一次性来源层迁移回调与 lifecycle / config-kv 方法。"""

from __future__ import annotations

import json
import logging
import sqlite3
from functools import partial
from pathlib import Path
from typing import Annotated, Final, Self

from app.core.config_sources import config_revision
from app.core.sqlite_state import (
    Migration,
    SQLiteDiagnostics,
    SQLiteStateDatabase,
    load_sql,
    utc_now_text,
)
from app.services.infrastructure.config.diagnostics import (
    config_state_projection,
    inspect_config_database,
)
from app.services.infrastructure.config.state import (
    dump_json,
    load_json_object,
    migrate_legacy_secret_payload,
)
from app.services.infrastructure.workspace_activity.workspace_activity import (
    WorkspaceActivityCursorGoneError,
    WorkspaceActivityMixin,
    WorkspaceActivityPage,
    WorkspaceActivityRecord,
    WorkspaceActivityService,
)
from app.services.infrastructure.workspace_config_events.workspace_config_events import (
    WorkspaceConfigEventMixin,
)
from app.services.infrastructure.workspace_config_source.workspace_config_source import (
    WorkspaceConfigSourceMixin,
)

from .apply import WorkspaceStateStoreApplyMixin
from .collaboration_maintenance import CollaborationMaintenance
from .migrations.v28_sqlite_to_v29_sqlite import (
    migrate as migrate_task_session_associations,
)
from .migrations.v34_sqlite_to_v35_sqlite import (
    migrate as retire_task_dispatch_policy,
)
from .migrations.v34_sqlite_to_v35_sqlite import require_equivalent_task_actions
from .pending import WorkspaceStateStorePendingMixin
from .restart import WorkspaceStateStoreRestartMixin
from .snapshot import WorkspaceStateStoreSnapshotMixin
from .thread_idle import ThreadIdlePeriods

__all__ = [
    "WorkspaceActivityCursorGoneError",
    "WorkspaceActivityPage",
    "WorkspaceActivityRecord",
    "WorkspaceActivityService",
    "WorkspaceStateStore",
]

logger = logging.getLogger(__name__)


def _migrate_workspace_config_into_source_layers(
    connection: sqlite3.Connection,
) -> None:
    """一次性显式迁移：把 legacy ``workspace_config`` 残留行并入权威 layer 表后删表。

    - 只有当 ``workspace_config`` 有行、``config_source_layers`` 无同 key 行时，
      才补一条等价 present layer 行（``layer_revision``/``source_generation``/``uri``
      按下标初始化，digest 由 payload 计算）——这是运行时覆盖读从旧表迁到权威表的
      唯一活兼容来源，必须还原语义。
    - 同 key 两表都在时必须逐字等价，冲突即 fail-closed，绝不静默择一。
    - 迁移后物理 DROP 该表；不双读、不留别名、不扫描重建。
    """

    exists = connection.execute(
        load_sql(__package__, "migrations/legacy_config/exists.sql")
    ).fetchone()
    if exists is None:
        return
    rows = connection.execute(
        load_sql(__package__, "migrations/legacy_config/read_mirror.sql")
    ).fetchall()
    for row in rows:
        config_key = str(row[0])
        config_version = int(row[1])
        payload_json = str(row[2])
        updated_at = str(row[3])
        try:
            payload = load_json_object(
                payload_json, field=f"workspace_config payload (key={config_key})"
            )
        except (TypeError, ValueError) as error:
            raise RuntimeError(
                "legacy workspace_config 迁移失败：payload 非法，无法并入 "
                f"config_source_layers: key={config_key}: {error}"
            ) from error
        layer = connection.execute(
            load_sql(__package__, "migrations/legacy_config/read_source.sql"),
            (config_key,),
        ).fetchone()
        if layer is not None:
            layer_payload = (
                load_json_object(str(layer[1]), field="source layer payload")
                if layer[1] is not None
                else None
            )
            if str(layer[0]) != "present" or layer_payload != payload:
                raise RuntimeError(
                    "legacy workspace_config 与权威 config_source_layers 同 key 但"
                    f"语义不一致，拒绝静默择一: key={config_key}"
                )
            continue
        connection.execute(
            load_sql(
                __package__, "migrations/legacy_config/insert_source.sql"
            ),
            (
                config_key,
                config_version,
                payload_json,
                config_revision(payload),
                updated_at,
            ),
        )
        logger.warning(
            "legacy workspace_config 行已一次性并入 config_source_layers: key=%s",
            config_key,
        )
    connection.execute(
        load_sql(__package__, "migrations/legacy_config/drop_mirror.sql")
    )


assert __package__ is not None

_WORKSPACE_MIGRATIONS: Annotated[
    tuple[Migration, ...],
    "backyard.version:workspace.state.sqlite", "backyard.contract-files:migrations/*.sql",
] = (
    load_sql(__package__, "migrations/001.sql"),
    load_sql(__package__, "migrations/002.sql"),
    load_sql(__package__, "migrations/003.sql"),
    load_sql(__package__, "migrations/004.sql"),
    load_sql(__package__, "migrations/005.sql"),
    load_sql(__package__, "migrations/006.sql"),
    load_sql(__package__, "migrations/007.sql"),
    load_sql(__package__, "migrations/008.sql"),
    load_sql(__package__, "migrations/009.sql"),
    load_sql(__package__, "migrations/010.sql"),
    load_sql(__package__, "migrations/011.sql"),
    load_sql(__package__, "migrations/012.sql"),
    # 配置来源位置改以 URI 表达（real path 不持久化）：丢弃旧真实路径列、新增 URI 列。
    # 旧值一律不迁移（列本身即被删除）；新列可空，sqlite 层不可寻址即写 NULL。
    load_sql(__package__, "migrations/013.sql"),
    # 一次性显式迁移：把 legacy workspace_config 残留行并入权威 config_source_layers
    # 后物理 DROP 该镜像表（彻底根除表级双轨）。遇同 key 语义冲突 fail-closed。
    _migrate_workspace_config_into_source_layers,
    load_sql(__package__, "migrations/015.sql"),
    load_sql(__package__, "migrations/016.sql"),
    load_sql(__package__, "migrations/017.sql"),
    load_sql(__package__, "migrations/018.sql"),
    load_sql(__package__, "migrations/019.sql"),
    load_sql(__package__, "migrations/020.sql"),
    load_sql(__package__, "migrations/021.sql"),
    load_sql(__package__, "migrations/022.sql"),
    load_sql(__package__, "migrations/023.sql"),
    load_sql(__package__, "migrations/024.sql"),
    load_sql(__package__, "migrations/025.sql"),
    load_sql(__package__, "migrations/026.sql"),
    load_sql(__package__, "migrations/027.sql"),
    load_sql(__package__, "migrations/v27_sqlite_to_v28_sqlite.sql"),
    migrate_task_session_associations,
    load_sql(__package__, "migrations/028.sql"),
    load_sql(__package__, "migrations/v30_sqlite_to_v31_sqlite.sql"),
    load_sql(__package__, "migrations/v31_sqlite_to_v32_sqlite.sql"),
    load_sql(__package__, "migrations/v32_sqlite_to_v33_sqlite.sql"),
    load_sql(__package__, "migrations/v33_sqlite_to_v34_sqlite.sql"),
    retire_task_dispatch_policy,
    load_sql(__package__, "migrations/v35_sqlite_to_v36_sqlite.sql"),
    load_sql(__package__, "migrations/v36_sqlite_to_v37_sqlite.sql"),
)

WORKSPACE_SCHEMA_VERSION: Final = len(_WORKSPACE_MIGRATIONS)


def validate_upgrade_source(connection: sqlite3.Connection, current: int) -> None:
    if 16 <= current < 35:
        require_equivalent_task_actions(connection)


def preview_schema_version(workspace_root: Path) -> int | None:
    """只读预检：库缺失返回 None；不创建、不迁移、不加锁。"""
    return SQLiteStateDatabase.preview_upgrade(
        workspace_root.expanduser() / ".bkyd" / "state" / "workspace.sqlite",
        _WORKSPACE_MIGRATIONS,
        validate_source=validate_upgrade_source,
    )


class WorkspaceStateStore(
    WorkspaceActivityMixin,
    WorkspaceConfigEventMixin,
    WorkspaceConfigSourceMixin,
    WorkspaceStateStoreApplyMixin,
    WorkspaceStateStoreSnapshotMixin,
    WorkspaceStateStorePendingMixin,
    WorkspaceStateStoreRestartMixin,
):
    @staticmethod
    def inspect_configuration(workspace_root: Path) -> dict[str, object]:
        return inspect_config_database(
            workspace_root / ".bkyd/state/workspace.sqlite",
            partial(config_state_projection, include_fanout=True, pending_fields="candidate_ref"),
            migrations=_WORKSPACE_MIGRATIONS,
        )

    def __init__(self, *, workspace_root: Path, require_current: bool = False) -> None:
        self.workspace_root = workspace_root.expanduser().resolve()
        path = self.workspace_root / ".bkyd" / "state" / "workspace.sqlite"
        # 新工作区还没有可补登记的会话。已有 catalog 的还原来源仍需原 owner 核对。
        fresh = not path.exists() and not (self.workspace_root / ".bkyd/navigation/session-catalog.sqlite").exists()
        self._database = SQLiteStateDatabase(
            path=path,
            schema_version=len(_WORKSPACE_MIGRATIONS),
            migrations=_WORKSPACE_MIGRATIONS,
            require_current=require_current,
        )
        if fresh:
            self.advance_thread_recovery_coverage(expected="", after=None)
        self.collaboration_maintenance = CollaborationMaintenance(self._database.connection)
        self.thread_idle_periods = ThreadIdlePeriods(self._database.borrow)

    @property
    def path(self) -> Path:
        return self._database.path

    def connection(self) -> sqlite3.Connection:
        return self._database.connection()

    def register_thread_recovery(self, session_id: str, thread_id: str) -> bool:
        with self._database.borrow() as connection:
            return connection.execute(
                "INSERT INTO thread_recovery_candidates VALUES (?, ?) ON CONFLICT DO NOTHING",
                (session_id, thread_id),
            ).rowcount == 1

    def unregister_thread_recovery(self, session_id: str, thread_id: str) -> None:
        with self._database.borrow() as connection:
            connection.execute(
                "DELETE FROM thread_recovery_candidates WHERE session_id=? AND thread_id=?",
                (session_id, thread_id),
            )

    def has_thread_recovery(self, session_id: str, thread_id: str) -> bool:
        with self._database.borrow() as connection:
            return connection.execute(
                "SELECT 1 FROM thread_recovery_candidates WHERE session_id=? AND thread_id=?",
                (session_id, thread_id),
            ).fetchone() is not None

    def pending_thread_recoveries(
        self, *, after: tuple[str, str] | None = None, limit: int = 64,
    ) -> list[tuple[str, str]]:
        if limit <= 0:
            raise ValueError("恢复分页大小必须为正数")
        with self._database.borrow() as connection:
            rows = connection.execute(
                "SELECT session_id, thread_id FROM thread_recovery_candidates "
                "WHERE (session_id,thread_id)>(?,?) ORDER BY session_id,thread_id LIMIT ?",
                (*(after or ("", "")), limit),
            )
            return [(row[0], row[1]) for row in rows]

    def thread_recovery_coverage(self) -> str | None:
        with self._database.borrow() as connection:
            row = connection.execute("SELECT after_session FROM thread_recovery_coverage WHERE singleton=1").fetchone()
            if row is None:
                raise RuntimeError("Thread 恢复索引缺少覆盖进度")
            return row[0]

    def advance_thread_recovery_coverage(self, *, expected: str, after: str | None) -> bool:
        if after is not None and after <= expected:
            raise ValueError("恢复覆盖进度不能倒退")
        with self._database.borrow() as connection:
            return connection.execute(
                "UPDATE thread_recovery_coverage SET after_session=? WHERE singleton=1 AND after_session=?",
                (after, expected),
            ).rowcount == 1

    def diagnostics(self) -> SQLiteDiagnostics:
        return self._database.diagnostics()

    def migrate_legacy_config_secrets(self, config_key: str) -> tuple[str, ...]:
        """升级权威 layer 表中的秘密引用。

        字面量 key 保留原文（已受支持）；只有旧版本写入的不可逆
        ``literal-sha256:`` 摘要才会被记为阻断路径。
        """

        connection = self._database.connection()
        blocked: set[str] = set()
        try:
            connection.execute("BEGIN IMMEDIATE")
            source_row = connection.execute(
                """
                SELECT payload_json, previous_payload_json
                FROM config_source_layers WHERE config_key = ?
                """,
                (config_key,),
            ).fetchone()
            if source_row is not None:
                migrated_payload = None
                migrated_previous = None
                if source_row[0] is not None:
                    migrated_payload, paths = migrate_legacy_secret_payload(
                        json.loads(str(source_row[0]))
                    )
                    blocked.update(paths)
                if source_row[1] is not None:
                    migrated_previous, paths = migrate_legacy_secret_payload(
                        json.loads(str(source_row[1]))
                    )
                    blocked.update(paths)
                connection.execute(
                    """
                    UPDATE config_source_layers
                    SET payload_json = ?, previous_payload_json = ?, updated_at = ?
                    WHERE config_key = ?
                    """,
                    (
                        dump_json(migrated_payload)
                        if migrated_payload is not None
                        else None,
                        dump_json(migrated_previous)
                        if migrated_previous is not None
                        else None,
                        utc_now_text(),
                        config_key,
                    ),
                )
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return tuple(sorted(blocked))

    def _next_config_revision(
        self,
        connection,
        *,
        config_domain: str,
    ) -> int:
        row = connection.execute(
            "SELECT next_revision FROM config_revision_meta WHERE config_domain = ?",
            (config_domain,),
        ).fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO config_revision_meta(config_domain, next_revision) VALUES (?, ?)",
                (config_domain, 2),
            )
            return 1
        revision = int(row[0])
        connection.execute(
            "UPDATE config_revision_meta SET next_revision = ? WHERE config_domain = ?",
            (revision + 1, config_domain),
        )
        return revision

    def close(self) -> None:
        self._database.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
