"""catalog 只读查询一条垂直链路。

承载子节点计数/分页、节点投影读取、面包屑、最近 session 祖先、后代
session ID、按 main thread 反查、全表一致性校验与 locator 绝对路径解析。

错误分类沿用宿主约定：``TypeError`` 输入类型错误、``ValueError`` 输入形态
非法、``KeyError`` 目标行不存在、``RuntimeError`` 语义冲突。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.identifier import validate_thread_id
from app.core.session_catalog_store._schema import (
    _LOCATOR_PREFIX,
    _NODE_COLUMNS,
    _SESSION_LIST_FINGERPRINT_PARTS,
    _SESSION_LIST_INDEX_NAME,
)
from app.core.session_catalog_store.contracts import (
    CatalogMaintenanceRequiredError,
    SessionCatalogNode,
    _validate_workspace_id,
)
from app.core.session_catalog_store.validators import (
    checked_session_path,
    validate_path_budget,
    validate_session_storage_identity,
    validate_storage_relative_locator,
)

_CATALOG_CHILD_ORDER = "kind != 'folder', catalog_casefold(display_name), node_id"

# 根级 active session 直接可见；其它候选只有完整 active 祖先链到根才可见。
# UNION 在损坏的环上收敛；孤儿/环与旧从根遍历行为一致，不成为列表成员。
_SESSION_LIST_VISIBLE = """
    kind = 'session' AND state = 'active' AND archived_at IS NULL
    AND (candidate.parent_node_id IS NULL OR (
        WITH RECURSIVE ancestors(node_id, parent_node_id, state, archived_at) AS (
            SELECT node_id, parent_node_id, state, archived_at FROM nodes
            WHERE node_id = candidate.parent_node_id
            UNION
            SELECT parent.node_id, parent.parent_node_id, parent.state, parent.archived_at
            FROM nodes AS parent JOIN ancestors AS child
                ON parent.node_id = child.parent_node_id
            WHERE child.state = 'active'
        )
        SELECT MIN(state = 'active' AND archived_at IS NULL) AND MAX(parent_node_id IS NULL)
        FROM ancestors
    ))
"""


@dataclass(frozen=True)
class CatalogReadRange:
    catalog_revision: int
    nodes: list[SessionCatalogNode]
    parent_session_ids: dict[str, str | None]
    visible_node_ids: frozenset[str]
    node_ids_with_children: frozenset[str]
    total: int = 0
    offset: int = 0
    parent_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)


class CatalogQueriesMixin:
    """catalog 只读查询方法族（唯一实现点）。"""

    def require_session_archive_open(
        self, session_id: str, archived_at: str | None, thread_id: str | None,
    ) -> None:
        """调用方持准入锁，传入同一范围内读取的 Session 节点状态。"""
        if archived_at is not None:
            raise SessionArchiveConflictError("session_archived", session_id, thread_id, "会话已归档，请先恢复会话")
        if self.session_archival_pending(session_id):
            raise SessionArchiveConflictError("archive_in_progress", session_id, thread_id, "会话正在归档，请等待停止收尾")

    def session_archival_pending(self, session_id: str) -> bool:
        with self.read_transaction() as connection:
            # SQLite 需要显式匹配归档回执的部分索引条件，才能按会话查找。
            return connection.execute(
                "SELECT 1 FROM navigation_mutation_records "
                "WHERE target_node_id = ? AND kind IN ('archive_session', 'restore_session') "
                "AND kind = 'archive_session' AND state = 'running' LIMIT 1",
                (session_id,),
            ).fetchone() is not None

    def session_archive_operation(self, session_id: str) -> sqlite3.Row | None:
        with self.read_transaction() as connection:
            return connection.execute(
                "SELECT operation_id, queue_seq AS sequence, state, receipt_revision, error_detail "
                "FROM navigation_mutation_records WHERE target_node_id = ? "
                "AND kind IN ('archive_session', 'restore_session') AND state != 'queued' "
                "ORDER BY queue_seq DESC LIMIT 1",
                (session_id,),
            ).fetchone()

    def latest_session_archive_sequence(self, session_id: str) -> int:
        with self.read_transaction() as connection:
            row = connection.execute(
                "SELECT queue_seq FROM navigation_mutation_records WHERE target_node_id=? "
                "AND kind IN ('archive_session', 'restore_session') AND kind='archive_session' AND state='committed' "
                "ORDER BY queue_seq DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return 0 if row is None else int(row[0])

    def read_catalog_children(
        self, parent_node_id: str | None, *, limit: int | None,
        page_offset: Callable[[int, int], int], minimum_catalog_revision: int,
    ) -> CatalogReadRange:
        """同一事务只投影本页；版本下限先于父节点存在性判断。"""
        with self.read_transaction() as connection:
            revision = _catalog_revision_in(connection, minimum_catalog_revision)
            if parent_node_id is not None:
                parent = self._node_from_row(self._require_node(connection, parent_node_id))
                if parent.node_id not in self._catalog_range_in(connection, revision, [parent]).visible_node_ids:
                    raise KeyError(f"会话目录节点不存在: {parent_node_id}")
            total = int(connection.execute(
                "SELECT COUNT(*) FROM nodes WHERE parent_node_id IS ? AND state = 'active' AND archived_at IS NULL",
                (parent_node_id,),
            ).fetchone()[0])
            offset = page_offset(revision, total)
            rows = connection.execute(
                f"SELECT {_NODE_COLUMNS} FROM nodes WHERE parent_node_id IS ? AND state = 'active' AND archived_at IS NULL "
                f"ORDER BY {_CATALOG_CHILD_ORDER} LIMIT ? OFFSET ?",
                (parent_node_id, -1 if limit is None else limit, offset),
            ).fetchall()
            result = self._catalog_range_in(connection, revision, [self._node_from_row(row) for row in rows])
            return CatalogReadRange(
                revision, result.nodes, result.parent_session_ids,
                result.visible_node_ids, result.node_ids_with_children, total, offset,
            )

    def read_archived_sessions(
        self, *, query: str, limit: int, page_offset: Callable[[int, int], int],
    ) -> CatalogReadRange:
        with self.read_transaction() as connection:
            revision = _catalog_revision_in(connection, 0)
            predicate = (
                "kind = 'session' AND state = 'active' AND archived_at IS NOT NULL "
                "AND (instr(catalog_casefold(display_name), ?) OR instr(node_id, ?))"
            )
            filters = (query, query)
            total = int(connection.execute(
                f"SELECT COUNT(*) FROM nodes WHERE {predicate}", filters,
            ).fetchone()[0])
            offset = page_offset(revision, total)
            rows = connection.execute(
                f"SELECT {_NODE_COLUMNS} FROM nodes WHERE {predicate} "
                "ORDER BY archived_at DESC, node_id LIMIT ? OFFSET ?",
                (*filters, limit, offset),
            ).fetchall()
            result = self._catalog_range_in(connection, revision, [self._node_from_row(row) for row in rows], include_parent_paths=True)
            return replace(result, total=total, offset=offset)

    def read_catalog_nodes(self, node_ids: list[str], *, minimum_catalog_revision: int) -> CatalogReadRange:
        """指定 ID 的有界可见性确认；不从某一分页推断目标不存在。"""
        with self.read_transaction() as connection:
            revision = _catalog_revision_in(connection, minimum_catalog_revision)
            nodes = []
            for node_id in sorted(set(node_ids)):
                row = connection.execute(f"SELECT {_NODE_COLUMNS} FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
                if row is not None:
                    nodes.append(self._node_from_row(row))
            return self._catalog_range_in(connection, revision, nodes)

    def read_catalog_breadcrumb(self, node_id: str, *, minimum_catalog_revision: int) -> CatalogReadRange:
        with self.read_transaction() as connection:
            revision = _catalog_revision_in(connection, minimum_catalog_revision)
            nodes = []
            current_id: str | None = node_id
            visited: set[str] = set()
            while current_id is not None:
                if current_id in visited:
                    raise RuntimeError(f"会话目录包含循环: {current_id}")
                visited.add(current_id)
                node = self._node_from_row(self._require_node(connection, current_id))
                nodes.append(node)
                current_id = node.parent_node_id
            return self._catalog_range_in(connection, revision, list(reversed(nodes)))

    def _catalog_range_in(self, connection: sqlite3.Connection, revision: int, nodes: list[SessionCatalogNode], *,
                          include_parent_paths: bool = False) -> CatalogReadRange:
        by_id = {node.node_id: node for node in nodes}
        parents: dict[str, str | None] = {}
        paths: dict[str, tuple[str, ...]] = {}
        visible: set[str] = set()
        children: set[str] = set()
        for node in nodes:
            nearest = None
            active = node.state == "active" and node.archived_at is None
            current_id = node.parent_node_id
            visited = {node.node_id}
            path = []
            while current_id is not None:
                if current_id in visited:
                    raise RuntimeError(f"会话目录包含循环: {current_id}")
                visited.add(current_id)
                parent = by_id.get(current_id)
                if parent is None:
                    parent = self._node_from_row(self._require_node(connection, current_id))
                    by_id[current_id] = parent
                if nearest is None and parent.kind == "session":
                    nearest = parent.node_id
                if include_parent_paths:
                    path.append(parent.display_name)
                active &= parent.state == "active" and parent.archived_at is None
                current_id = parent.parent_node_id
            parents[node.node_id] = nearest
            if path:
                paths[node.node_id] = tuple(reversed(path))
            if active:
                visible.add(node.node_id)
                if connection.execute(
                    "SELECT 1 FROM nodes WHERE parent_node_id = ? AND state = 'active' AND archived_at IS NULL LIMIT 1", (node.node_id,),
                ).fetchone() is not None:
                    children.add(node.node_id)
        return CatalogReadRange(revision, nodes, parents, frozenset(visible), frozenset(children), parent_paths=paths)

    def count_children(self, node_id: str) -> int:
        """返回直接子节点数。"""
        with self.read_transaction() as connection:
            self._require_node(connection, node_id)
            row = connection.execute(
                "SELECT COUNT(*) FROM nodes WHERE parent_node_id = ?",
                (node_id,),
            ).fetchone()
            return int(row[0])

    def get_node(self, node_id: str, *, connection: sqlite3.Connection | None = None) -> SessionCatalogNode:
        """返回节点投影；不存在抛 KeyError。"""
        if connection is not None:
            return self._node_from_row(self._require_node(connection, node_id))
        # 同一连接的写入由 total_changes 识别，其它连接的提交由 data_version 识别。
        # 只保留最近一个不可变节点，事务内的读取始终走调用方的原快照。
        with self._connection_lock:
            self._ensure_open()
            db = self._connection
            if db.in_transaction:
                raise sqlite3.OperationalError("目录连接已有事务，读取节点须传入原连接")
            cached = self._last_node
            version = db.execute("PRAGMA data_version").fetchone()[0]
            if (cached is not None and cached[0] == db.total_changes and cached[1] == version
                    and cached[2].node_id == node_id):
                return cached[2]
            node = self._node_from_row(self._require_node(db, node_id))
            self._last_node = db.total_changes, version, node
            return node

    def read_node_with_session_parent(
        self, node_id: str
    ) -> tuple[SessionCatalogNode, str | None]:
        """同一读事务取得节点及最近会话祖先，不拼接第二套父子关系。"""
        with self.read_transaction() as connection:
            node = self._node_from_row(self._require_node(connection, node_id))
            current_id = node.parent_node_id
            visited = {node_id}
            while current_id is not None:
                if current_id in visited:
                    raise RuntimeError(f"会话目录包含循环: {current_id}")
                visited.add(current_id)
                row = connection.execute(
                    "SELECT kind, parent_node_id FROM nodes WHERE node_id = ?",
                    (current_id,),
                ).fetchone()
                if row is None:
                    raise RuntimeError(f"物理会话节点父节点不存在: {current_id}")
                if row["kind"] == "session":
                    return node, current_id
                current_id = row["parent_node_id"]
            return node, None

    def read_session_list_page(
        self, *, skip: int, limit: int, cursor: str | None
    ) -> tuple[list[SessionCatalogNode], dict[str, str | None], int, str | None, bool]:
        """SQLite 索引确定可见成员与排序；Python 只读取本页及其最近会话祖先。"""
        if limit < 1:
            raise ValueError(f"会话列表 limit 必须大于 0: limit={limit}")
        with self.read_transaction() as connection:
            # 分量已由同一 nodes 表的表达式索引在写入时算好；COUNT/SUM
            # 只返回固定大小标量，不把全表成员或逐成员 UDF 搬回 Python。
            sums = ", ".join(
                f"COALESCE(SUM(session_list_member_part(node_id, created_at, {part})), 0)"
                for part in range(_SESSION_LIST_FINGERPRINT_PARTS)
            )
            summary = connection.execute(
                f"SELECT COUNT(*), {sums} FROM nodes AS candidate "
                f"INDEXED BY {_SESSION_LIST_INDEX_NAME} WHERE {_SESSION_LIST_VISIBLE}"
            ).fetchone()
            total = int(summary[0])
            revision = hashlib.sha256(json.dumps(
                tuple(summary), separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            offset = _decode_session_list_cursor(cursor, revision=revision) if cursor is not None else skip
            if offset < 0 or offset > total:
                raise ValueError(f"会话列表 cursor offset 越界: offset={offset}, total={total}")
            page_rows = connection.execute(
                f"SELECT {_NODE_COLUMNS} FROM nodes AS candidate "
                f"INDEXED BY {_SESSION_LIST_INDEX_NAME} WHERE {_SESSION_LIST_VISIBLE} "
                "ORDER BY session_list_created_us(created_at) DESC, node_id ASC "
                "LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            nodes = [self._node_from_row(row) for row in page_rows]
            ancestors: dict[str, sqlite3.Row] = {}
            parents: dict[str, str | None] = {}
            for node in nodes:
                current_id = node.parent_node_id
                visited = {node.node_id}
                while current_id is not None:
                    if current_id in visited:
                        raise RuntimeError(f"会话目录包含循环: {current_id}")
                    visited.add(current_id)
                    if current_id not in ancestors:
                        parent = connection.execute(
                            "SELECT kind, parent_node_id FROM nodes WHERE node_id = ?",
                            (current_id,),
                        ).fetchone()
                        if parent is None:
                            raise RuntimeError(f"物理会话节点父节点不存在: {current_id}")
                        ancestors[current_id] = parent
                    parent = ancestors[current_id]
                    if parent["kind"] == "session":
                        break
                    current_id = parent["parent_node_id"]
                parents[node.node_id] = current_id
            next_offset = offset + len(nodes)
            has_more = next_offset < total
            return (
                nodes, parents, total,
                _encode_session_list_cursor(next_offset, revision=revision) if has_more else None,
                has_more,
            )

    def maintenance_node_range(self, *, after: str, limit: int) -> list[tuple[str, bool]]:
        """按主键只访问一页节点，保留归档 Session 并让游标跨过 folder。"""
        with self.read_transaction() as connection:
            return self._active_session_node_range(connection, after=after, limit=limit)

    def diagnostic_session_range(self, *, after: str, limit: int) -> tuple[int, list[tuple[str, str | None]]]:
        """按目录主键限制候选，沿原导航可见性返回可搜索 Session 的名称。"""
        with self.read_transaction() as connection:
            revision = _catalog_revision_in(connection, 0)
            rows = connection.execute(
                f"""SELECT node_id, CASE WHEN ({_SESSION_LIST_VISIBLE}) THEN display_name END
                    FROM (SELECT * FROM nodes WHERE node_id>? ORDER BY node_id LIMIT ?) AS candidate
                    ORDER BY node_id""", (after, limit),
            ).fetchall()
            return revision, [(row[0], row[1]) for row in rows]

    def history_source_node_range(self, *, after: str, limit: int) -> tuple[int, list[tuple[str, bool]]]:
        """历史来源分页把原导航 revision 和同一短快照中的节点一并交付。"""
        with self.read_transaction() as connection:
            return _catalog_revision_in(connection, 0), self._active_session_node_range(
                connection, after=after, limit=limit,
            )

    @staticmethod
    def _active_session_node_range(connection: sqlite3.Connection, *, after: str, limit: int) -> list[tuple[str, bool]]:
        return [(row[0], row[1]) for row in connection.execute(
            "SELECT node_id, kind='session' AND state='active' FROM nodes "
            "WHERE node_id>? ORDER BY node_id LIMIT ?", (after, limit),
        )]

    def read_nodes_snapshot(
        self, *, check: Callable[[], None] | None = None,
        kind: Literal["session", "folder"] | None = None,
    ) -> tuple[int, list[SessionCatalogNode]]:
        """在同一只读事务中返回 navigation revision 与指定类型节点行。"""
        with self.read_transaction() as connection:
            if check is not None:
                check()
            generation_row = connection.execute(
                "SELECT navigation_revision FROM catalog_metadata "
                "WHERE singleton_id = 1"
            ).fetchone()
            if generation_row is None:
                raise CatalogMaintenanceRequiredError(
                    "session catalog 缺少 navigation revision 记录"
                )
            nodes: list[SessionCatalogNode] = []
            with closing(connection.execute(
                f"SELECT {_NODE_COLUMNS} FROM nodes "
                "WHERE (? IS NULL OR kind = ?) ORDER BY node_id",
                (kind, kind),
            )) as rows:
                for row in rows:
                    if check is not None:
                        check()
                    nodes.append(self._node_from_row(row))
            return int(generation_row[0]), nodes

    def read_reachable_nodes(
        self, *, include_deleting: bool,
        kind: Literal["session", "folder"] | None = None,
    ) -> list[SessionCatalogNode]:
        """同一读快照从根枚举，按稳定 ID 返回节点及所需的删除中子树。"""
        with self.read_transaction() as connection:
            # 按父索引递归一次，避免为每个节点打开事务并查询空子页。
            rows = connection.execute(
                f"""
                WITH RECURSIVE reachable(node_id) AS (
                    SELECT node_id FROM nodes
                    WHERE parent_node_id IS NULL AND (? OR state = 'active')
                    UNION ALL
                    SELECT child.node_id FROM nodes AS child
                    JOIN reachable AS parent ON child.parent_node_id = parent.node_id
                    WHERE ? OR child.state = 'active'
                )
                SELECT {_NODE_COLUMNS} FROM nodes
                WHERE node_id IN (SELECT node_id FROM reachable)
                    AND (? IS NULL OR kind = ?) ORDER BY node_id
                """,
                (include_deleting, include_deleting, kind, kind),
            ).fetchall()
            return [self._node_from_row(row) for row in rows]

    def list_children(
        self,
        parent_node_id: str | None,
        *,
        limit: int,
        cursor: str | None = None,
    ) -> tuple[list[SessionCatalogNode], str | None, bool]:
        """按 node_id 游标稳定分页返回直接子节点。

        ``parent_node_id`` 为 None 时返回根级节点；``cursor`` 是上一页最后
        一个 node_id，下一页从其之后开始。
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError(f"limit 必须是正整数: {limit!r}")
        with self.read_transaction() as connection:
            if parent_node_id is not None:
                self._require_node(connection, parent_node_id)
            if cursor is None:
                rows = connection.execute(
                    f"SELECT {_NODE_COLUMNS} FROM nodes "
                    "WHERE parent_node_id IS ? ORDER BY node_id LIMIT ?",
                    (parent_node_id, limit + 1),
                ).fetchall()
            else:
                rows = connection.execute(
                    f"SELECT {_NODE_COLUMNS} FROM nodes "
                    "WHERE parent_node_id IS ? AND node_id > ? "
                    "ORDER BY node_id LIMIT ?",
                    (parent_node_id, cursor, limit + 1),
                ).fetchall()
            has_more = len(rows) > limit
            items = [self._node_from_row(row) for row in rows[:limit]]
            next_cursor = items[-1].node_id if has_more and items else None
            return items, next_cursor, has_more

    def breadcrumb(self, node_id: str) -> list[SessionCatalogNode]:
        """返回从根到该节点（含自身）的节点链。"""
        with self.read_transaction() as connection:
            chain: list[SessionCatalogNode] = []
            visited: set[str] = set()
            current_id: str | None = node_id
            while current_id is not None:
                if current_id in visited:
                    raise RuntimeError(f"会话目录包含循环: {current_id}")
                visited.add(current_id)
                row = self._require_node(connection, current_id)
                chain.append(self._node_from_row(row))
                current_id = row["parent_node_id"]
            chain.reverse()
            return chain

    def nearest_session_ancestor(self, node_id: str) -> str | None:
        """返回最近的 session 祖先 ID（不含自身；传 parent 语义）。

        从父节点开始向上找第一个 kind 为 session 的祖先。
        """
        with self.read_transaction() as connection:
            row = self._require_node(connection, node_id)
            current_id = row["parent_node_id"]
            visited: set[str] = set()
            while current_id is not None:
                if current_id in visited:
                    raise RuntimeError(f"会话目录包含循环: {current_id}")
                visited.add(current_id)
                current_row = self._require_node(connection, current_id)
                if current_row["kind"] == "session":
                    return str(current_row["node_id"])
                current_id = current_row["parent_node_id"]
            return None

    def descendant_session_ids(self, node_id: str) -> list[str]:
        """递归 CTE 返回全部后代 session ID（不含自身，按 node_id 排序）。"""
        with self.read_transaction() as connection:
            self._require_node(connection, node_id)
            rows = connection.execute(
                """
                WITH RECURSIVE descendants(node_id, kind) AS (
                    SELECT node_id, kind FROM nodes WHERE parent_node_id = ?
                    UNION
                    SELECT n.node_id, n.kind FROM nodes n
                    JOIN descendants d ON n.parent_node_id = d.node_id
                )
                SELECT node_id FROM descendants WHERE kind = 'session'
                ORDER BY node_id
                """,
                (node_id,),
            ).fetchall()
            return [str(row[0]) for row in rows]

    def get_session_by_main_thread(
        self,
        workspace_id: str,
        main_thread_id: str,
    ) -> SessionCatalogNode:
        """按 (workspace_id, main_thread_id) 返回唯一 session 节点。"""
        with self.read_transaction() as connection:
            row = connection.execute(
                f"SELECT {_NODE_COLUMNS} FROM nodes "
                "WHERE workspace_id = ? AND main_thread_id = ? AND kind = 'session'",
                (workspace_id, main_thread_id),
            ).fetchone()
            if row is None:
                raise KeyError(
                    "main_thread_id 对应的 session 不存在: "
                    f"workspace_id={workspace_id}, main_thread_id={main_thread_id}"
                )
            return self._node_from_row(row)

    def verify_workspace_consistency(self, *, workspace_id: str) -> None:
        """同一快照核本工作区全部保留记录、父链与冻结存储身份。"""
        _validate_workspace_id(workspace_id)
        with self.read_transaction() as connection:
            mismatch = connection.execute(
                "SELECT 'nodes' AS owner, node_id AS record_id, workspace_id FROM nodes WHERE workspace_id != ? "
                "UNION ALL SELECT 'session_creation_records', session_creation_idempotency_key, workspace_id "
                "FROM session_creation_records WHERE workspace_id != ? "
                "UNION ALL SELECT 'subtree_delete_records', subtree_delete_idempotency_key, workspace_id "
                "FROM subtree_delete_records WHERE workspace_id != ? "
                "UNION ALL SELECT 'fork_retention_claims', fork_retention_claim_id, workspace_id "
                "FROM fork_retention_claims WHERE workspace_id != ? LIMIT 1",
                (workspace_id,) * 4,
            ).fetchone()
            if mismatch is not None:
                raise CatalogMaintenanceRequiredError(
                    "session catalog workspace 不一致，须进入维护模式核对并保留原数据: "
                    f"owner={mismatch['owner']}, record_id={mismatch['record_id']}, "
                    f"record_workspace={mismatch['workspace_id']!r}, backend_workspace={workspace_id!r}"
                )
            self.verify_subtree_delete_records(connection=connection)
            self.verify_creation_record_envelopes(connection=connection)
            self.verify_fork_retention_claims(connection=connection)
            self.verify_fork_source_captures(connection=connection)
            rows = connection.execute(
                "SELECT node_id, parent_node_id, workspace_id FROM nodes"
            ).fetchall()
            identities = connection.execute(
                "SELECT node_id AS session_id, main_thread_id, created_at, "
                "storage_relative_locator, 'nodes' AS owner FROM nodes WHERE kind = 'session' "
                "UNION ALL SELECT session_id, main_thread_id, created_at, "
                "storage_relative_locator, 'session_creation_records' AS owner "
                "FROM session_creation_records WHERE state = 'preparing'"
            )
            for identity in identities:
                try:
                    locator = identity["storage_relative_locator"]
                    validate_session_storage_identity(
                        identity["session_id"], datetime.fromisoformat(identity["created_at"]), locator,
                    )
                    validate_thread_id(identity["main_thread_id"])
                    validate_path_budget(self.sessions_root, locator[len(_LOCATOR_PREFIX):])
                except (TypeError, ValueError) as error:
                    raise CatalogMaintenanceRequiredError(
                        "session catalog 存储身份损坏，须进入维护模式核对并保留原数据: "
                        f"owner={identity['owner']}, session_id={identity['session_id']}"
                    ) from error
        by_id = {str(row["node_id"]): row for row in rows}
        for row in rows:
            parent_node_id = row["parent_node_id"]
            if parent_node_id is None:
                continue
            parent = by_id.get(str(parent_node_id))
            if parent is None:
                raise RuntimeError(
                    "会话目录父节点缺失: "
                    f"node_id={row['node_id']}, parent_node_id={parent_node_id}"
                )
        # 在本次快照内复用已确认无环的父链，避免深层目录重复追溯到根。
        verified: set[str] = set()
        for row in rows:
            visited: set[str] = set()
            current = row
            while current["parent_node_id"] is not None:
                current_id = str(current["node_id"])
                if current_id in verified:
                    break
                if current_id in visited:
                    raise RuntimeError(f"会话目录包含循环: {current_id}")
                visited.add(current_id)
                current = by_id[str(current["parent_node_id"])]
            verified.update(visited)

    def resolve_session_locator(self, locator: str) -> Path:
        """解析 locator 为 sessions_root 下的绝对路径；先过形态与预算校验。"""
        validate_storage_relative_locator(locator)
        relative = locator[len(_LOCATOR_PREFIX):]
        return checked_session_path(self.sessions_root, relative)

def _session_list_created_us(created_at: str) -> int:
    """排序精度与 Python aware datetime 一致，不使用 SQLite 毫秒日期函数。"""
    moment = datetime.fromisoformat(created_at).astimezone(UTC)
    delta = moment - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _session_list_member_fingerprint(node_id: str, created_at: str) -> bytes:
    """表达式索引成员指纹；保留旧成员定义中的 datetime 文本规范化。"""
    encoded = json.dumps(
        (node_id, str(datetime.fromisoformat(created_at))),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).digest()


def catalog_node_insertion_index(connection: sqlite3.Connection, node: SessionCatalogNode) -> int:
    """节点在同一可见父目录中的排序位置。"""
    return int(connection.execute(
        "SELECT COUNT(*) FROM nodes WHERE parent_node_id IS ? "
        "AND state = 'active' AND archived_at IS NULL "
        f"AND ({_CATALOG_CHILD_ORDER}) < (?, catalog_casefold(?), ?)",
        (node.parent_node_id, int(node.kind != "folder"), node.display_name, node.node_id),
    ).fetchone()[0])


def _catalog_revision_in(connection: sqlite3.Connection, minimum: int) -> int:
    row = connection.execute("SELECT navigation_revision FROM catalog_metadata WHERE singleton_id = 1").fetchone()
    if row is None:
        raise CatalogMaintenanceRequiredError("session catalog 缺少 navigation revision 记录")
    revision = int(row[0])
    if revision < minimum:
        raise RuntimeError(f"会话目录权威版本低于读取下限: catalog_revision={revision}, minimum_catalog_revision={minimum}")
    return revision


def _register_session_list_functions(connection: sqlite3.Connection) -> None:
    """每个 catalog 连接都注册同一派生索引函数，包含只读重开。"""
    connection.create_function("catalog_casefold", 1, str.casefold, deterministic=True)
    connection.create_function(
        "session_list_created_us", 1, _session_list_created_us, deterministic=True
    )
    cached_fingerprint = lru_cache(maxsize=64)(_session_list_member_fingerprint)

    def session_list_member_part(node_id: str, created_at: str, part: int) -> int:
        fingerprint = cached_fingerprint(node_id, created_at)
        return int.from_bytes(fingerprint[part * 4 : (part + 1) * 4], "big")

    connection.create_function(
        "session_list_member_part", 3, session_list_member_part, deterministic=True
    )


def _encode_session_list_cursor(offset: int, *, revision: str) -> str:
    payload = json.dumps(
        {"offset": offset, "revision": revision},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_session_list_cursor(cursor: str, *, revision: str) -> int:
    """解析会话列表分页 cursor；revision 变化时显式报错，不静默降级。"""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (
        ValueError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        binascii.Error,
    ) as error:
        raise ValueError("会话列表 cursor 格式无效") from error
    if not isinstance(payload, dict):
        raise TypeError("会话列表 cursor 格式无效")
    if payload.get("revision") != revision:
        raise ValueError("会话列表已更新，请从第一页重新加载")
    offset = payload.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("会话列表 cursor offset 无效")
    return offset
