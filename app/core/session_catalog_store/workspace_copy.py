"""会话目录导入的操作记录；目录可见性仍由原 nodes 发布事务决定。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.abstractions.state_conflict import ClientStateConflictError
from app.core.identifier import (
    create_prefixed_id,
    create_prefixed_id_at,
    to_epoch_ms,
    uuid7_datetime_from_hex,
)
from app.core.session_catalog_store.validators import validate_operation_idempotency_key

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable
    from datetime import datetime


class WorkspaceCopyConflict(ClientStateConflictError):
    def __init__(self, message: str, code: str = "workspace_copy_conflict") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CopyDirectoryNode:
    source_node_id: str
    parent_node_id: str | None
    name: str
    revision: int
    main_thread_id: str | None
    archived_at: datetime | None


@dataclass(frozen=True, slots=True)
class CopyCatalogEntry:
    operation_id: str
    source_node_id: str
    source_revision: int | None
    source_main_thread_id: str | None
    target_node_id: str
    target_parent_id: str | None
    target_main_thread_id: str | None
    display_name: str
    archived_at: str | None
    catalog_revision: int | None
    error: str | None
    retryable: int


def read_copy_entry(connection: sqlite3.Connection, target_node_id: str) -> CopyCatalogEntry:
    row = connection.execute(
        "SELECT * FROM workspace_copy_entries WHERE target_node_id = ?", (target_node_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"目标节点不属于会话导入操作: {target_node_id}")
    return CopyCatalogEntry(**dict(row))


def require_copy_publication(
    connection: sqlite3.Connection, entry: CopyCatalogEntry, *, workspace_id: str,
) -> None:
    """与发布共用短事务；核对映射父链，不把一般归档父级开放给创建。"""
    operation = connection.execute(
        "SELECT workspace_id, cancelled FROM workspace_copy_operations WHERE operation_id = ?",
        (entry.operation_id,),
    ).fetchone()
    if operation["workspace_id"] != workspace_id:
        raise WorkspaceCopyConflict("会话导入的目标工作区不匹配")
    if operation["cancelled"]:
        raise WorkspaceCopyConflict("会话导入已取消", "workspace_copy_cancelled")
    if entry.error is not None and not entry.retryable:
        raise WorkspaceCopyConflict(entry.error)
    # 映射记录不做导航权威；实际父链的每一跳都与已提交映射核对。
    ancestors = connection.execute(
        """
        WITH RECURSIVE chain(node_id, parent_id, archived_at, catalog_revision, retryable, error) AS (
            SELECT target_node_id, target_parent_id, archived_at, catalog_revision, retryable, error
            FROM workspace_copy_entries WHERE target_node_id = ?
            UNION ALL
            SELECT copy.target_node_id, copy.target_parent_id, copy.archived_at, copy.catalog_revision, copy.retryable, copy.error
            FROM workspace_copy_entries copy JOIN chain ON copy.target_node_id = chain.parent_id
            WHERE copy.operation_id = ?
        )
        SELECT chain.node_id, chain.catalog_revision IS NULL AND (chain.error IS NULL OR chain.retryable) AS waiting
        FROM chain LEFT JOIN nodes
          ON nodes.node_id = chain.node_id
        WHERE chain.catalog_revision IS NULL OR nodes.state IS NOT 'active'
          OR nodes.workspace_id IS NOT ? OR nodes.parent_node_id IS NOT chain.parent_id
          OR nodes.archived_at IS NOT chain.archived_at
          OR EXISTS (
              SELECT 1 FROM navigation_mutation_records op WHERE op.target_node_id = chain.node_id
                AND op.kind IN ('archive_session', 'restore_session') AND op.state = 'running'
          )
          OR (chain.archived_at IS NOT NULL AND ?)
        ORDER BY waiting ASC LIMIT 1
        """,
        (entry.target_parent_id, entry.operation_id, workspace_id,
         entry.target_main_thread_id is not None and entry.archived_at is None),
    ).fetchone()
    if ancestors is not None:
        raise WorkspaceCopyConflict(
            f"导入分支的目标父级未发布、已移除或归档状态变化: {ancestors['node_id']}",
            "workspace_copy_parent_pending" if ancestors["waiting"] else "workspace_copy_conflict",
        )


def record_copy_publication(connection: sqlite3.Connection, entry: CopyCatalogEntry) -> CopyCatalogEntry:
    revision = connection.execute(
        "SELECT navigation_revision FROM catalog_metadata WHERE singleton_id = 1",
    ).fetchone()[0]
    connection.execute(
        "UPDATE workspace_copy_entries SET catalog_revision = ?, error = NULL, retryable = 0 WHERE target_node_id = ?",
        (revision, entry.target_node_id),
    )
    return read_copy_entry(connection, entry.target_node_id)


class WorkspaceCopyMixin:
    def begin_workspace_copy(
        self, *, operation_id: str, workspace_id: str, source_workspace_id: str,
        source_catalog_revision: int, source_scope_json: str, folder_name: str,
        nodes: Iterable[CopyDirectoryNode],
    ) -> CopyCatalogEntry:
        validate_operation_idempotency_key(operation_id)
        with self.write_transaction() as connection:
            previous = connection.execute(
                "SELECT workspace_id, source_workspace_id, source_catalog_revision, source_scope_json "
                "FROM workspace_copy_operations WHERE operation_id = ?", (operation_id,),
            ).fetchone()
            preimage = (workspace_id, source_workspace_id, source_catalog_revision, source_scope_json)
            if previous is not None and tuple(previous) != preimage:
                raise WorkspaceCopyConflict("同一导入操作不能修改来源范围或目标工作区")
            if previous is None:
                connection.execute(
                    "INSERT INTO workspace_copy_operations "
                    "(operation_id, workspace_id, source_workspace_id, source_catalog_revision, source_scope_json) "
                    "VALUES (?, ?, ?, ?, ?)", (operation_id, *preimage),
                )
                root_id = create_prefixed_id("ses")
                connection.execute(
                    "INSERT INTO workspace_copy_entries "
                    "(operation_id, source_node_id, target_node_id, display_name) VALUES (?, '', ?, ?)",
                    (operation_id, root_id, folder_name),
                )
                mapped = {None: root_id}
                for node in nodes:
                    target_id = create_prefixed_id("ses")
                    created_at = uuid7_datetime_from_hex(target_id[4:])
                    main = create_prefixed_id_at("thr", to_epoch_ms(created_at)) if node.main_thread_id is not None else None
                    connection.execute(
                        "INSERT INTO workspace_copy_entries "
                        "(operation_id, source_node_id, source_revision, source_main_thread_id, target_node_id, target_parent_id, "
                        " target_main_thread_id, display_name, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (operation_id, node.source_node_id, node.revision, node.main_thread_id, target_id, mapped[node.parent_node_id], main,
                         node.name, node.archived_at.isoformat() if node.archived_at is not None else None),
                    )
                    mapped[node.source_node_id] = target_id
            return self._copy_entry_for_source(connection, operation_id, "")

    def workspace_copy_results(self, operation_id: str, *, workspace_id: str) -> tuple[str, bool, list[tuple[CopyCatalogEntry, bool, str | None]]]:
        with self.read_transaction() as connection:
            operation = connection.execute(
                "SELECT source_scope_json, cancelled FROM workspace_copy_operations WHERE operation_id = ? AND workspace_id = ?",
                (operation_id, workspace_id),
            ).fetchone()
            if operation is None:
                raise KeyError(f"目标工作区没有该导入操作: {operation_id}")
            rows = connection.execute(
                "SELECT entry.*, nodes.state IS 'active' AS node_present, "
                "json_extract(creation.request_intent_json, '$.plan.captured_at') AS captured_at "
                "FROM workspace_copy_entries entry "
                "LEFT JOIN nodes ON nodes.node_id = entry.target_node_id "
                "LEFT JOIN session_creation_records creation ON creation.session_id = entry.target_node_id "
                "WHERE entry.operation_id = ?",
                (operation_id,),
            )
            results = []
            for row in rows:
                values = dict(row)
                present = values.pop("node_present")
                captured_at = values.pop("captured_at")
                results.append((CopyCatalogEntry(**values), bool(present), captured_at))
            return operation["source_scope_json"], bool(operation["cancelled"]), results

    def workspace_copy_progress(
        self, operation_id: str, *, workspace_id: str, after_revision: int | None,
    ) -> tuple[int, int, int | None, bool] | None:
        """首次读总数；其后只按该批次的提交版本区间读增量，不读目录或历史。"""
        with self.read_transaction() as connection:
            operation = connection.execute(
                "SELECT cancelled FROM workspace_copy_operations WHERE operation_id = ? AND workspace_id = ?",
                (operation_id, workspace_id),
            ).fetchone()
            if operation is None:
                return None
            revision = connection.execute("SELECT navigation_revision FROM catalog_metadata WHERE singleton_id = 1").fetchone()[0]
            committed = connection.execute(
                "SELECT COUNT(*) FROM workspace_copy_entries "
                "WHERE operation_id = ? AND source_main_thread_id IS NOT NULL AND catalog_revision > ?",
                (operation_id, after_revision if after_revision is not None else -1),
            ).fetchone()[0]
            total = connection.execute(
                "SELECT COUNT(*) FROM workspace_copy_entries WHERE operation_id = ? AND source_main_thread_id IS NOT NULL",
                (operation_id,),
            ).fetchone()[0] if after_revision is None else None
            return revision, committed, total, bool(operation["cancelled"])

    def record_workspace_copy_error(self, target_node_id: str, *, message: str, retryable: bool) -> None:
        with self.write_transaction() as connection:
            connection.execute(
                "UPDATE workspace_copy_entries SET error = ?, retryable = ? "
                "WHERE target_node_id = ? AND catalog_revision IS NULL",
                (message, retryable, target_node_id),
            )

    def workspace_copies_to_abort(self, *, workspace_id: str, before: str) -> list[tuple[str, str, str]]:
        with self.read_transaction() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT entry.operation_id, entry.source_node_id, reason FROM ("
                "SELECT entry.*, CASE WHEN op.cancelled THEN '会话导入已取消' "
                "WHEN entry.error IS NOT NULL AND NOT entry.retryable THEN entry.error "
                "WHEN creation.record_created_at < ? THEN '原导入快照已过期，不能在同批重新捕获' END AS reason "
                "FROM session_creation_records creation JOIN workspace_copy_entries entry ON entry.target_node_id = creation.session_id "
                "JOIN workspace_copy_operations op USING (operation_id) "
                "WHERE creation.workspace_id = ? AND creation.purpose = 'workspace_copy' "
                "AND creation.state = 'preparing' AND entry.catalog_revision IS NULL) entry WHERE reason IS NOT NULL",
                (before, workspace_id),
            )]

    def check_workspace_copy_publication(self, target_node_id: str, *, workspace_id: str) -> None:
        with self.read_transaction() as connection:
            require_copy_publication(connection, read_copy_entry(connection, target_node_id), workspace_id=workspace_id)

    def workspace_copy_source_workspace(self, operation_id: str, *, workspace_id: str) -> str:
        with self.read_transaction() as connection:
            row = connection.execute(
                "SELECT source_workspace_id FROM workspace_copy_operations WHERE operation_id = ? AND workspace_id = ?",
                (operation_id, workspace_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"目标工作区没有该导入操作: {operation_id}")
            return row[0]

    def workspace_copy_entry(self, operation_id: str, source_node_id: str) -> CopyCatalogEntry:
        with self.read_transaction() as connection:
            return self._copy_entry_for_source(connection, operation_id, source_node_id)

    @staticmethod
    def _copy_entry_for_source(
        connection: sqlite3.Connection, operation_id: str, source_node_id: str,
    ) -> CopyCatalogEntry:
        row = connection.execute(
            "SELECT * FROM workspace_copy_entries WHERE operation_id = ? AND source_node_id = ?",
            (operation_id, source_node_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"导入操作没有该来源节点: {operation_id}, {source_node_id}")
        return CopyCatalogEntry(**dict(row))

    def cancel_workspace_copy(self, operation_id: str, *, workspace_id: str) -> None:
        with self.write_transaction() as connection:
            result = connection.execute(
                "UPDATE workspace_copy_operations SET cancelled = 1 WHERE operation_id = ? AND workspace_id = ?",
                (operation_id, workspace_id),
            )
            if result.rowcount != 1:
                raise KeyError(f"目标工作区没有该导入操作: {operation_id}")

    def publish_workspace_copy_folder(self, target_node_id: str, *, workspace_id: str) -> CopyCatalogEntry:
        with self.write_transaction() as connection:
            entry = read_copy_entry(connection, target_node_id)
            if entry.target_main_thread_id is not None:
                raise ValueError("目标节点不是本批导入文件夹")
            if entry.catalog_revision is not None:
                return entry
            require_copy_publication(connection, entry, workspace_id=workspace_id)
            # 只查已占用的候选名称；普通目标目录无需重扫或修改。
            suffix = 1
            name = entry.display_name
            while connection.execute(
                "SELECT 1 FROM nodes WHERE kind = 'folder' AND workspace_id = ? "
                "AND parent_node_id IS ? AND display_name = ? LIMIT 1",
                (workspace_id, entry.target_parent_id, name),
            ).fetchone():
                suffix += 1
                name = f"{entry.display_name} ({suffix})"
            self.create_folder(target_node_id, workspace_id, entry.target_parent_id, name, connection=connection)
            return record_copy_publication(connection, entry)
