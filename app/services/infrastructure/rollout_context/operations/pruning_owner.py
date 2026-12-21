"""v2 checkpoint/view pruning owner（由 RolloutContextStore 组合）。

pruning 只通过 host 的锁、连接与事务薄壳工作，不持有第二套连接、提交
路径或锁；规划与执行都沿用 host 已冻结的 offset/lineage 不变量。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text as _now
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    update_pruned_checkpoint_rewind_bases,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutPruningPlan,
    )
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

# 计划与提交共用资格条件。保留记录可以独立于消息水位变化。
_PRUNABLE = """
    c.status = 'active'
    AND NOT EXISTS (
        SELECT 1 FROM checkpoint_namespace_state AS ns
        JOIN branches AS branch ON branch.branch_id = ns.active_branch_id
        WHERE ns.checkpoint_ns = c.checkpoint_ns
          AND branch.status = 'active' AND branch.head_checkpoint_id = c.checkpoint_id
    )
    AND NOT EXISTS (
        SELECT 1 FROM retention_refs AS ref
        WHERE ref.status = 'active' AND (ref.target_view_id = c.view_id OR ref.reference_id = c.checkpoint_id)
    )
    AND NOT EXISTS (
        SELECT 1 FROM fork_origins AS fork
        WHERE fork.relationship = 'pinned'
          AND (fork.source_view_id = c.view_id OR fork.source_checkpoint_id = c.checkpoint_id)
    )
"""


class RolloutPruningOwner:
    """按 active checkpoint/view lineage 规划并执行逻辑裁剪。"""

    def __init__(self, host: RolloutStorage) -> None:
        self._host = host

    def reclaim_free_pages(self, session_id: str, thread_id: str) -> bool:
        """每轮限量回收空闲页，保留隐式 rowid 和已发出的历史游标。"""
        try:
            with self._host.read_connection(session_id, thread_id) as connection:
                free_pages, = connection.execute("PRAGMA freelist_count").fetchone()
                if free_pages < 32:
                    pages, = connection.execute("PRAGMA page_count").fetchone()
                    page_size, = connection.execute("PRAGMA page_size").fetchone()
                    index = self._host.index_path(session_id, thread_id=thread_id)
                    if index.stat().st_size == pages * page_size:
                        return False
        except RolloutNotMaterializedError:
            return False
        with self._host.write_connection(session_id, thread_id) as connection:
            connection.execute("PRAGMA incremental_vacuum(256)").fetchall()
            # 不等待正在翻页的读快照；若主文件仍大于已提交页数，下轮补做 checkpoint。
            _, frames, checkpointed = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            remaining, = connection.execute("PRAGMA freelist_count").fetchone()
            return remaining >= 32 or checkpointed < frames

    def plan_pruning(
        self,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        retain_checkpoint_ids: Iterable[str] = (),
        audit_before_sequence: int | None = None,
    ) -> RolloutPruningPlan:
        from app.services.infrastructure.rollout_context.storage.primitives import (
            RolloutPruningCandidate,
            RolloutPruningPlan,
        )

        session_id = self._host._session_id_from_owner_scope(thread_id)
        retained = tuple(dict.fromkeys(retain_checkpoint_ids))
        with self._host.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
            connection = snapshot.connection
            shared_segments = self._host._path_resolver.retained_shared_fork_segments(session_id, thread_id)
            held_views = {segment.view_id for segment in shared_segments}
            held_checkpoints = {segment.checkpoint_id for segment in shared_segments}
            query = f"SELECT c.checkpoint_id,c.view_id FROM checkpoints AS c WHERE c.checkpoint_ns=? AND {_PRUNABLE}"
            params: list[object] = [checkpoint_ns]
            if retained:
                query += (
                    " AND c.checkpoint_id NOT IN ("
                    + ",".join("?" for _ in retained)
                    + ")"
                )
                params.extend(retained)
            if audit_before_sequence is not None:
                query += " AND c.commit_id < ?"
                params.append(audit_before_sequence)
            query += " ORDER BY c.commit_id"
            candidates = tuple(
                RolloutPruningCandidate(
                    checkpoint_id=str(checkpoint_id), view_id=str(view_id),
                    reason="unreferenced_checkpoint",
                )
                for checkpoint_id, view_id in connection.execute(query, params)
                if view_id not in held_views and checkpoint_id not in held_checkpoints
            )
            return RolloutPruningPlan(
                snapshot.rollout_id, snapshot.manifest.committed_sequence, candidates,
            )

    def execute_pruning(
        self, thread_id: str, plan: RolloutPruningPlan, checkpoint_ns: str = ""
    ) -> tuple[str, ...]:
        session_id = self._host._session_id_from_owner_scope(thread_id)
        with self._host.write_connection(session_id, thread_id, checkpoint_ns, history_prune=bool(plan.candidates)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._host._manifest_from_connection(connection, checkpoint_ns)
            if (current.rollout_id, current.committed_sequence) != (plan.rollout_id, plan.committed_sequence):
                raise RuntimeError("pruning plan 不属于当前 rollout 水位")
            if not plan.candidates:
                connection.rollback()
                return ()
            shared_segments = self._host._path_resolver.retained_shared_fork_segments(session_id, thread_id)
            held_views = {segment.view_id for segment in shared_segments}
            held_checkpoints = {segment.checkpoint_id for segment in shared_segments}
            transaction_id = create_uuid_hex()
            timestamp = _now()
            checkpoint_ids = tuple(candidate.checkpoint_id for candidate in plan.candidates)
            for candidate in plan.candidates:
                if candidate.view_id in held_views or candidate.checkpoint_id in held_checkpoints:
                    raise RuntimeError(f"pruning checkpoint 已受 Fork 保留: {candidate.checkpoint_id}")
                marked = connection.execute(
                    "UPDATE checkpoints AS c SET status='pruned' "
                    f"WHERE c.checkpoint_id=? AND c.checkpoint_ns=? AND c.view_id=? AND {_PRUNABLE}",
                    (candidate.checkpoint_id, checkpoint_ns, candidate.view_id),
                )
                if marked.rowcount != 1:
                    raise RuntimeError(
                        f"pruning checkpoint 已受保留或状态变化: {candidate.checkpoint_id}"
                    )
                self._host._insert_control(
                    connection,
                    "prune_marked",
                    "checkpoint",
                    candidate.checkpoint_id,
                    None,
                    candidate.view_id,
                    candidate.checkpoint_id,
                    {"reason": candidate.reason, "physical_jsonl": False},
                    transaction_id,
                    timestamp,
                )
            update_pruned_checkpoint_rewind_bases(connection, checkpoint_ns, checkpoint_ids)
            connection.execute(
                "UPDATE checkpoint_namespace_state SET projection_epoch = projection_epoch + 1, updated_at = ? WHERE checkpoint_ns = ?",
                (timestamp, checkpoint_ns),
            )
            connection.execute(
                "UPDATE database_meta SET history_view_revision = history_view_revision + 1, updated_at = ? WHERE singleton_id = 1",
                (timestamp,),
            )
            connection.commit()
        return checkpoint_ids


__all__ = ["RolloutPruningOwner"]
