"""v2 cross-session fork identity/materialization owners。

所有复制操作只消费已提交 v2 storage state；source 坐标进入 lineage audit，
目标运行时只使用 target-local identity。
"""

from __future__ import annotations

import json
import sqlite3
from typing import NamedTuple

from app.core.sqlite_state import utc_now_text as _now
from app.domain.session_catalog import ForkSourceCaptureRecord
from app.services.infrastructure.rollout_context.fork.validation import (
    one_of_text,
    optional_text,
    required_sha256,
    required_text,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import strict_text


class _ForkMaterializationJournal(NamedTuple):
    materialization_id: str
    fork_id: str
    target_session_id: str
    source_session_id: str
    source_checkpoint_id: str | None
    source_view_id: str | None
    fork_mode: str
    relationship: str
    source_thread_id: str
    target_thread_id: str
    checkpoint_ns: str
    source_snapshot_sha256: str
    status: str


_JOURNAL_IDENTITY = ",".join(_ForkMaterializationJournal._fields[:-1])

def fork_installation_identity(capture: ForkSourceCaptureRecord, source_checkpoint_id: str | None) -> tuple:
    request = json.loads(capture.request_json)
    if (capture.source_session_id, capture.source_thread_id) == (capture.target_session_id, capture.target_thread_id):
        raise ValueError("fork 不能覆盖来源 Thread")
    return (
        capture.materialization_id, capture.fork_id, capture.target_session_id, capture.source_session_id,
        source_checkpoint_id, capture.captured_point.source_view_id, request["mode"], request["relationship"],
        capture.source_thread_id, capture.target_thread_id, request["checkpoint_ns"],
        required_sha256(capture.snapshot_sha256, field="source_snapshot_sha256"),
    )


def _read_installation_journal_row(
    connection: sqlite3.Connection, materialization_id: str,
) -> _ForkMaterializationJournal | None:
    row = connection.execute(
        f"SELECT {_JOURNAL_IDENTITY},status FROM fork_materializations WHERE materialization_id=?",
        (materialization_id,),
    ).fetchone()
    return _ForkMaterializationJournal(*row) if row is not None else None


def read_installation_journal(connection: sqlite3.Connection, identity: tuple) -> str | None:
    row = _read_installation_journal_row(connection, identity[0])
    if row is None:
        return None
    if row[:-1] != identity or row.status not in {"prepared", "target_committed", "committed"}:
        raise RuntimeError("fork journal 与冻结 operation 合同不一致")
    return row.status


def write_staged_fork_journal(
    connection: sqlite3.Connection, identity: tuple, *, rollback_offset: int, created_at: str,
) -> None:
    """目标 journal 与视图一同提交到暂存库，不为写 journal 单独建空库。"""
    connection.execute(
        f"INSERT INTO fork_materializations ({_JOURNAL_IDENTITY},status,rollback_jsonl_offset,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'prepared',?,?)",
        (*identity, rollback_offset, created_at),
    )


class ForkMaterializationJournalMixin:
    """fork journal 的 prepare、abort、completion 与 committed proof。"""

    def abort_fork_materialization(
        self, materialization_id: str, *, target_session_id: str,
        target_thread_id: str, checkpoint_ns: str = "",
    ) -> None:
        """只终结精确目标的 prepared operation，物理清理由创建 owner 执行。"""
        materialization_id = required_text(materialization_id, field="materialization_id")
        target_session_id = required_text(target_session_id, field="target_session_id")
        target_thread_id = required_text(target_thread_id, field="target_thread_id")
        checkpoint_ns = strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        owner = (target_session_id, target_thread_id, checkpoint_ns)
        with (
            self._storage._lock(target_thread_id, checkpoint_ns, session_id=target_session_id),
            self._storage._connect(target_thread_id, checkpoint_ns, session_id=target_session_id) as connection,
        ):
            if current_scope(connection) != (target_session_id, target_thread_id):
                raise RuntimeError("fork abort 当前存储 owner 不一致")
            row = connection.execute(
                "SELECT status FROM fork_materializations WHERE materialization_id=? "
                "AND target_session_id=? AND target_thread_id=? AND checkpoint_ns=?",
                (materialization_id, *owner),
            ).fetchone()
            if row is not None:
                if row[0] not in {"prepared", "aborted"}:
                    raise RuntimeError("已提交 fork 必须由创建 owner 终结，不能回滚历史事实")
                connection.execute(
                    "UPDATE fork_materializations SET status='aborted',error_message=? "
                    "WHERE materialization_id=? AND target_session_id=? AND target_thread_id=? "
                    "AND checkpoint_ns=? AND status='prepared'",
                    ("fork 创建已终止", materialization_id, *owner),
                )
        self._storage._active_fork_materializations.discard(owner)


    def read_pinned_retention_source(
        self, capture: ForkSourceCaptureRecord,
    ) -> tuple[str | None, str | None, str]:
        """从目标已提交的 journal 核实冻结选点，返回安装时使用的原 checkpoint。"""
        request = json.loads(capture.request_json)
        with self._storage._connect(
            capture.target_thread_id, request["checkpoint_ns"],
            session_id=capture.target_session_id, read_only=True,
        ) as connection:
            row = _read_installation_journal_row(connection, capture.materialization_id)
        if row is None or request["relationship"] != "pinned" or row.status not in {"target_committed", "committed"}:
            raise RuntimeError("fork retention activation 与 target_committed journal 不一致")
        source_checkpoint_id = optional_text(row.source_checkpoint_id, field="source_checkpoint_id")
        if row[:-1] != fork_installation_identity(capture, source_checkpoint_id):
            raise RuntimeError("fork retention activation 与冻结 capture 不一致")
        return source_checkpoint_id, row.source_view_id, row.checkpoint_ns

    def complete_fork_materialization(
        self, *, materialization_id: str, target_session_id: str,
        target_thread_id: str, checkpoint_ns: str,
    ) -> str:
        """退出 source snapshot scope 后，仅由目标 journal 完成 retention。"""
        if self._storage.fork_paths.source_snapshot(target_session_id) is not None:
            raise RuntimeError("fork completion target 不能是 source snapshot")
        with self._storage._lock(target_thread_id, checkpoint_ns, session_id=target_session_id):
            if not self._storage.index_path(target_session_id, checkpoint_ns, thread_id=target_thread_id).is_file():
                raise RuntimeError("fork completion 缺少目标索引")
            with self._storage._connect(target_thread_id, checkpoint_ns, session_id=target_session_id) as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT fork_id, source_session_id, source_checkpoint_id, source_view_id, "
                    "relationship, status, target_session_id, target_thread_id, checkpoint_ns, "
                    "source_snapshot_sha256 FROM fork_materializations WHERE materialization_id = ?",
                    (materialization_id,),
                ).fetchone()
                if row is None or row[6:9] != (target_session_id, target_thread_id, checkpoint_ns):
                    raise RuntimeError("fork completion journal target scope 不一致")
                fork_id = required_text(row[0], field="fork_materializations.fork_id")
                source_session_id = required_text(row[1], field="fork_materializations.source_session_id")
                if self._storage.fork_paths.source_snapshot(source_session_id) is not None:
                    raise RuntimeError("fork retention 必须在 source snapshot scope 释放后完成")
                optional_text(row[2], field="fork_materializations.source_checkpoint_id")
                optional_text(row[3], field="fork_materializations.source_view_id")
                relationship = one_of_text(row[4], {"pinned", "detached"}, field="fork_materializations.relationship")
                status = one_of_text(row[5], {"target_committed", "committed"}, field="fork_materializations.status")
                required_sha256(row[9], field="fork_materializations.source_snapshot_sha256")
                if status == "committed":
                    self._storage._active_fork_materializations.discard((target_session_id, target_thread_id, checkpoint_ns))
                    return fork_id
                if relationship == "pinned":
                    claim = self._catalog_store().get_fork_retention_claim(fork_id)
                    if (claim.source_session_id, claim.target_session_id, claim.state) != (
                        source_session_id, target_session_id, "active",
                    ):
                        raise RuntimeError("pinned fork completion 必须先由异步 owner 激活原 source claim")
                result = connection.execute(
                    "UPDATE fork_materializations SET status = 'committed', committed_at = ?, error_message = NULL WHERE materialization_id = ? AND status = 'target_committed'",
                    (_now(), materialization_id),
                )
                if result.rowcount != 1:
                    raise RuntimeError(
                        f"fork materialization 未进入 committed: {materialization_id}"
                    )
        self._storage._active_fork_materializations.discard(
            (target_session_id, target_thread_id, checkpoint_ns)
        )
        return fork_id


    def read_committed_fork_materialization(
        self,
        *,
        target_session_id: str,
        source_session_id: str,
        source_thread_id: str,
        target_thread_id: str,
        source_checkpoint_id: str | None,
        source_view_id: str | None,
        fork_mode: str,
        relationship: str,
        checkpoint_ns: str,
        fork_id: str,
        materialization_id: str,
        source_snapshot_sha256: str,
        snapshot: RolloutReadSnapshot,
    ) -> tuple[str, str]:
        """从唯一 committed journal 复核完整 source/target capture 合同。"""
        target_session_id = required_text(target_session_id, field="target_session_id")
        source_session_id = required_text(source_session_id, field="source_session_id")
        source_thread_id = required_text(source_thread_id, field="source_thread_id")
        target_thread_id = required_text(target_thread_id, field="target_thread_id")
        source_checkpoint_id = optional_text(
            source_checkpoint_id, field="source_checkpoint_id"
        )
        source_view_id = optional_text(source_view_id, field="source_view_id")
        fork_id = required_text(fork_id, field="fork_id")
        materialization_id = required_text(
            materialization_id, field="materialization_id"
        )
        source_snapshot_sha256 = required_sha256(
            source_snapshot_sha256, field="source_snapshot_sha256"
        )
        if not isinstance(checkpoint_ns, str):
            raise TypeError("checkpoint_ns 必须是字符串")
        with self._storage.read_connection(
            target_session_id, target_thread_id, checkpoint_ns, snapshot=snapshot,
        ) as connection:
            rows = connection.execute(
                "SELECT materialization_id, fork_id, source_session_id, "
                "target_session_id, source_checkpoint_id, source_view_id, fork_mode, "
                "relationship, status, source_thread_id, target_thread_id, "
                "checkpoint_ns, source_snapshot_sha256 "
                "FROM fork_materializations WHERE target_session_id = ? "
                "AND target_thread_id=? AND checkpoint_ns=? AND materialization_id=? "
                "AND status='committed' LIMIT 2",
                (target_session_id, target_thread_id, checkpoint_ns, materialization_id),
            ).fetchall()
            if len(rows) != 1:
                raise RuntimeError(
                    "fork proof 要求 target 只有一条 committed materialization journal: "
                    f"target_session_id={target_session_id}, count={len(rows)}"
                )
            row = rows[0]
            actual = (
                required_text(row[0], field="fork_materializations.materialization_id"),
                required_text(row[1], field="fork_materializations.fork_id"),
                required_text(row[2], field="fork_materializations.source_session_id"),
                required_text(row[3], field="fork_materializations.target_session_id"),
                optional_text(row[4], field="fork_materializations.source_checkpoint_id"),
                optional_text(row[5], field="fork_materializations.source_view_id"),
                one_of_text(
                    row[6],
                    {"last_completed_turn_fork", "view_prefix_fork", "full_rollout_copy"},
                    field="fork_materializations.fork_mode",
                ),
                one_of_text(
                    row[7],
                    {"detached", "pinned"},
                    field="fork_materializations.relationship",
                ),
                one_of_text(
                    row[8], {"committed"}, field="fork_materializations.status"
                ),
                required_text(row[9], field="fork_materializations.source_thread_id"),
                required_text(row[10], field="fork_materializations.target_thread_id"),
                strict_text(
                    row[11],
                    field="fork_materializations.checkpoint_ns",
                    allow_empty=True,
                ),
                required_sha256(
                    row[12], field="fork_materializations.source_snapshot_sha256"
                ),
            )
        expected = (
            materialization_id,
            fork_id,
            source_session_id,
            target_session_id,
            source_checkpoint_id,
            source_view_id,
            fork_mode,
            relationship,
            "committed",
            source_thread_id,
            target_thread_id,
            checkpoint_ns,
            source_snapshot_sha256,
        )
        if actual != expected:
            raise RuntimeError(
                "committed fork journal 与 source/target snapshot 合同不一致: "
                f"expected={expected!r}, actual={actual!r}"
            )
        return actual[0], actual[1]
