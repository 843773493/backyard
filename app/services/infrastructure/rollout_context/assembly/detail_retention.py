"""详情 retention 的 SQLite 引用保护与可恢复 tombstone 提交边界。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import datetime

from app.domain.itemized.identity.detail_ref import DetailRef
from app.services.infrastructure.rollout_context.activation.schema import (
    require_resource_activation_schema,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.replay_retention import (
    APPLIED_RESOURCE_BODIES,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    read_local_scopes,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.transaction import strict_text

_REFERENCE_QUERY_BATCH_SIZE = 100

_APPLIED_RESOURCE_REFERENCE = (
    f"EXISTS (SELECT 1 FROM ({APPLIED_RESOURCE_BODIES}) applied WHERE applied.detail_ref={{detail_ref}})"
)

# 请求、激活快照或候选退役后，仍由原引用检查保护正文。
_RETIRED_DETAIL = (
    "("
    "detail.detail_kind='request_source' AND detail.retention_class='request_replay' "
    "AND EXISTS (SELECT 1 FROM context_assemblies assembly WHERE assembly.assembly_id=detail.assembly_id "
    "AND assembly.session_id=detail.session_id AND assembly.thread_id=detail.thread_id "
    "AND assembly.replay_retired_at IS NOT NULL) "
    "AND NOT EXISTS (SELECT 1 FROM context_assembly_explicit_selections selection WHERE selection.assembly_id=detail.assembly_id "
    "AND selection.detail_ref=detail.detail_ref AND selection.included=1)) OR ("
    f"detail.assembly_id='{RESOURCE_BODY_OWNER}' "
    "AND NOT EXISTS (SELECT 1 FROM executions WHERE outcome='unknown') "
    f"AND NOT {_APPLIED_RESOURCE_REFERENCE.format(detail_ref='detail.detail_ref')} "
    "AND detail.detail_ref NOT IN (SELECT detail_ref FROM resource_activation_bindings WHERE detail_ref IS NOT NULL)) OR ("
    "detail.retention_class IN ('resource_activation_payload','resource_activation_provenance') "
    "AND COALESCE((SELECT activation.payload_retired FROM resource_activation_snapshots activation "
    "WHERE activation.session_id=detail.session_id AND activation.thread_id=detail.thread_id "
    "AND activation.activation_snapshot_id=detail.assembly_id), "
    # Fork 可带走共享清单与使用者，原始写入清单的激活不一定属于 fork 选集。
    "CASE WHEN detail.retention_class='resource_activation_provenance' THEN EXISTS ("
    "SELECT 1 FROM resource_activation_snapshots activation WHERE activation.session_id=detail.session_id "
    "AND activation.thread_id=detail.thread_id AND activation.lineage_detail_ref=detail.detail_ref "
    "AND activation.payload_retired=1) ELSE 0 END)) OR ("
    "detail.retention_class='compaction_candidate' AND detail.detail_kind IN ('compaction_input','compaction_result') "
    "AND NOT EXISTS (SELECT 1 FROM context_compaction_candidates candidate "
    "WHERE candidate.candidate_id=substr(detail.assembly_id,length('compaction-')+1) "
    "AND candidate.checkpoint_ns=detail.checkpoint_ns))"
)

# 原任务回执仍引用派生输入。released 只解除来源 view 占用，不解除输入引用。
_DERIVED_DETAIL_REFERENCE = (
    "EXISTS (SELECT 1 FROM retention_refs WHERE reference_id={detail_ref} "
    "AND (reference_kind='derived_input' OR (reference_kind='derived_summary' AND status='active')))"
)

# 直接依赖属于原 contribution binding；只保护实际进入封存请求的摘要来源。
_SUMMARY_RESULT_REFERENCE = (
    "EXISTS (SELECT 1 FROM context_assembly_contributions contribution "
    "JOIN context_assemblies assembly USING(assembly_id) "
    "WHERE json_extract(contribution.binding_manifest_json,'$.source_binding.summary_result_ref')={detail_ref} "
    "AND assembly.status IN ('sealed','terminal') "
    "AND EXISTS (SELECT 1 FROM context_assembly_explicit_selections selection "
    "WHERE selection.assembly_id=assembly.assembly_id AND selection.included=1 "
    "AND selection.contribution_id=contribution.contribution_id))"
)


def _activation_referenced(
    connection: sqlite3.Connection,
    session_id: str,
    thread_id: str,
    detail_ref: str,
) -> bool:
    """activation catalog 引用同一受保护 detail 时也必须保护正文。

    activation snapshot 的 lineage manifest 与逐资源正文以 activation
    snapshot id（而不是 assembly id）作为 detail 的 assembly 段，因此无法被上面的
    context_assemblies 连接命中；retention 必须独立检查这几列，否则 sealed
    activation provenance 会被 tombstone 掉。当前 schema 缺失必须显式失败，
    只有已验证 schema 中不存在引用时才能回收。
    """
    require_resource_activation_schema(connection)
    if connection.execute(
        "SELECT 1 FROM resource_activation_snapshots WHERE session_id = ? "
        "AND thread_id = ? AND lineage_detail_ref = ? AND payload_retired=0 LIMIT 1",
        (session_id, thread_id, detail_ref),
    ).fetchone() is not None:
        return True
    return connection.execute(
        "SELECT 1 FROM resource_activation_bindings WHERE session_id = ? AND thread_id = ? "
        "AND (snapshot_ref = ? OR detail_ref = ?) UNION ALL SELECT 1 WHERE "
        + _APPLIED_RESOURCE_REFERENCE.format(detail_ref="?") + " LIMIT 1",
        (session_id, thread_id, detail_ref, detail_ref, detail_ref),
    ).fetchone() is not None


def _referenced(
    connection: sqlite3.Connection,
    session_id: str,
    thread_id: str,
    checkpoint_ns: str,
    detail_ref: str,
    assembly_id: str | None = None,
) -> bool:
    # assembly 整体诊断 detail 与每个 included source detail 都受保护。
    if connection.execute(
        "SELECT 1 FROM context_plan_details d JOIN context_assemblies a "
        "ON a.assembly_id = d.assembly_id AND a.session_id = d.session_id "
        "AND a.thread_id = d.thread_id "
        "WHERE d.session_id = ? AND d.thread_id = ? AND d.checkpoint_ns = ? AND d.detail_ref = ? "
        "AND (? IS NULL OR a.assembly_id = ?) AND a.status IN ('sealed','terminal') "
        "AND (a.detail_ref = d.detail_ref OR EXISTS ("
        "SELECT 1 FROM context_assembly_explicit_selections s WHERE s.assembly_id = a.assembly_id "
        "AND s.included = 1 AND s.detail_ref = d.detail_ref)) LIMIT 1",
        (session_id, thread_id, checkpoint_ns, detail_ref, assembly_id, assembly_id),
    ).fetchone() is not None:
        return True
    if connection.execute(
        "SELECT 1 WHERE " + _DERIVED_DETAIL_REFERENCE.format(detail_ref="?"), (detail_ref,),
    ).fetchone() is not None:
        return True
    # 候选结果沿原 detail 存储；未采用结果不能因没有普通 assembly selection 而被回收。
    if connection.execute(
        "SELECT 1 FROM context_compaction_candidates candidate JOIN context_plan_details detail "
        "ON detail.assembly_id='compaction-'||candidate.candidate_id "
        "WHERE candidate.checkpoint_ns=? AND detail.detail_ref=? AND candidate.discarded_reason IS NULL "
        "AND (candidate.applied_view_id IS NULL OR candidate.result_detail_ref=detail.detail_ref) LIMIT 1",
        (checkpoint_ns, detail_ref),
    ).fetchone() is not None:
        return True
    if connection.execute(
        "SELECT 1 FROM context_compaction_candidates WHERE predecessor_result_detail_ref=? "
        "AND discarded_reason IS NULL LIMIT 1", (detail_ref,),
    ).fetchone() is not None:
        return True
    if connection.execute(
        "SELECT 1 WHERE " + _SUMMARY_RESULT_REFERENCE.format(detail_ref="?"),
        (detail_ref,),
    ).fetchone() is not None:
        return True
    # sealed activation provenance/lineage 不是 context assembly 的附属 detail，
    # 必须由 activation catalog 自己的引用列保护。
    return _activation_referenced(connection, session_id, thread_id, detail_ref)


class DetailRetentionMixin:
    """GC 只允许在同一事务回收无封存引用的详情正文。"""

    def next_context_detail_expiration(
        self, session_id: str, thread_id: str, *, after: datetime,
    ) -> datetime | None:
        """已到期但仍有引用的详情等原引用释放时重新登记。"""
        with self._storage.open_read_snapshot(session_id, thread_id, None) as snapshot:
            value, = snapshot.connection.execute(
                "SELECT MIN(expires_at) FROM context_plan_details WHERE status='available' AND expires_at>?",
                (after.isoformat(),),
            ).fetchone()
        return datetime.fromisoformat(value) if value is not None else None

    def context_detail_gc_namespaces(
        self, session_id: str, thread_id: str, *, expired_before: datetime,
    ) -> tuple[str, ...]:
        """从既有线程库枚举过期详情的 namespace，不物化空线程或扫描正文。"""
        try:
            with self._storage.open_read_snapshot(session_id, thread_id, None) as snapshot:
                rows = snapshot.connection.execute(
                    "SELECT DISTINCT checkpoint_ns FROM context_plan_details detail "
                    "WHERE status='available' AND (expires_at <= ? OR ("
                    + _RETIRED_DETAIL + ")) ORDER BY checkpoint_ns",
                    (expired_before.isoformat(),),
                ).fetchall()
        except RolloutNotMaterializedError:
            return ()
        return tuple(strict_text(row[0], field="checkpoint_ns", allow_empty=True) for row in rows)

    def context_detail_gc_candidates(
        self, session_id: str, thread_id: str, *, expired_before: datetime, checkpoint_ns: str = "",
    ) -> dict[DetailRef, bool]:
        """返回到期或已退役正文；值指明是否随原所属事实退役。"""
        session_id = strict_text(session_id, field="list_expired_details.session_id")
        thread_id = strict_text(thread_id, field="list_expired_details.thread_id")
        checkpoint_ns = strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        if not isinstance(expired_before, datetime):
            raise TypeError("expired_before 必须是 datetime")
        try:
            with self._storage.read_connection(session_id, thread_id, checkpoint_ns) as connection:
                self._storage._require_current_rollout_format(connection)
                if current_scope(connection) != (session_id, thread_id):
                    raise ValueError("source-mismatch: detail GC owner 与 rollout catalog 不一致")
                scopes = read_local_scopes(connection)
                rows = connection.execute(
                    "SELECT detail_ref,session_id,thread_id,assembly_id, (" + _RETIRED_DETAIL
                    + ") AS retired FROM context_plan_details detail WHERE checkpoint_ns=? "
                    "AND status='available' "
                    "AND (expires_at<=? OR retired) ORDER BY detail_ref",
                    (checkpoint_ns, expired_before.isoformat()),
                ).fetchall()
        except RolloutNotMaterializedError:
            return {}
        result = {}
        for key, owner_session_id, owner_thread_id, assembly, retired in rows:
            ref = detail_ref_from_key(key)
            assembly = strict_text(assembly, field="assembly_id")
            ref.require_owner(owner_session_id, owner_thread_id, assembly)
            if (owner_session_id, owner_thread_id) not in scopes:
                raise ValueError("source-mismatch: detail manifest 不属于当前 rollout 的冻结本地 scope")
            result[ref] = bool(retired)
        return result

    def context_assembly_references_detail(
        self,
        session_id: str,
        thread_id: str,
        *,
        assembly_id: str,
        detail_ref: DetailRef,
        checkpoint_ns: str = "",
    ) -> bool:
        session_id = strict_text(session_id, field="context_assembly_references.session_id")
        thread_id = strict_text(thread_id, field="context_assembly_references.thread_id")
        assembly_id = strict_text(assembly_id, field="assembly_id")
        if detail_ref.assembly_id != assembly_id:
            raise ValueError("source-mismatch: detail_ref 不属于请求的 assembly")
        return detail_ref in self.find_referenced_context_details(
            session_id,
            thread_id,
            detail_refs=(detail_ref,),
            checkpoint_ns=checkpoint_ns,
        )

    def find_referenced_context_details(
        self,
        session_id: str,
        thread_id: str,
        *,
        detail_refs: Iterable[DetailRef],
        checkpoint_ns: str = "",
    ) -> frozenset[DetailRef]:
        """在一个只读连接内查出仍被封存 assembly/activation 引用的详情。"""
        session_id = strict_text(session_id, field="context_assembly_references.session_id")
        thread_id = strict_text(thread_id, field="context_assembly_references.thread_id")
        checkpoint_ns = strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        refs_by_key: dict[str, DetailRef] = {}
        for ref in detail_refs:
            if not isinstance(ref, DetailRef):
                raise TypeError("detail_refs 只能包含 DetailRef")
            refs_by_key.setdefault(detail_ref_key(ref), ref)
        if not refs_by_key:
            return frozenset()

        referenced: set[DetailRef] = set()
        try:
            with self._storage.read_connection(session_id, thread_id, checkpoint_ns) as connection:
                self._storage._require_current_rollout_format(connection)
                validated_scopes: set[tuple[str, str]] = set()
                for ref in refs_by_key.values():
                    scope = (ref.session_id, ref.thread_id)
                    if scope not in validated_scopes:
                        require_historical_scope(
                            connection, *scope, current_owner=(session_id, thread_id),
                        )
                        validated_scopes.add(scope)

                def query_referenced_detail_keys(
                    candidates: tuple[tuple[str, DetailRef], ...],
                    reference_predicate: str,
                    trailing_parameters: tuple[str, ...] = (),
                ) -> set[str]:
                    keys: set[str] = set()
                    for offset in range(0, len(candidates), _REFERENCE_QUERY_BATCH_SIZE):
                        batch = candidates[offset : offset + _REFERENCE_QUERY_BATCH_SIZE]
                        values_sql = ", ".join("(?, ?, ?, ?)" for _ in batch)
                        values = tuple(
                            value
                            for key, ref in batch
                            for value in (ref.session_id, ref.thread_id, key, ref.assembly_id)
                        )
                        rows = connection.execute(
                            "WITH candidates(session_id, thread_id, detail_ref, assembly_id) "
                            f"AS (VALUES {values_sql}) "
                            "SELECT c.detail_ref FROM candidates AS c WHERE "
                            f"{reference_predicate}",
                            (*values, *trailing_parameters),
                        ).fetchall()
                        keys.update(row[0] for row in rows)
                    return keys

                candidates = tuple(refs_by_key.items())
                context_keys = query_referenced_detail_keys(
                    candidates,
                    "EXISTS (SELECT 1 FROM context_plan_details AS d "
                    "JOIN context_assemblies AS a ON a.assembly_id = d.assembly_id "
                    "AND a.session_id = d.session_id AND a.thread_id = d.thread_id "
                    "WHERE d.session_id = c.session_id AND d.thread_id = c.thread_id "
                    "AND d.checkpoint_ns = ? AND d.detail_ref = c.detail_ref "
                    "AND a.assembly_id = c.assembly_id AND a.status IN ('sealed','terminal') "
                    "AND (a.detail_ref = d.detail_ref OR EXISTS ("
                    "SELECT 1 FROM context_assembly_explicit_selections AS s "
                    "WHERE s.assembly_id = a.assembly_id AND s.included = 1 "
                    "AND s.detail_ref = d.detail_ref)))",
                    (checkpoint_ns,),
                )
                context_keys.update(query_referenced_detail_keys(
                    candidates,
                    _DERIVED_DETAIL_REFERENCE.format(detail_ref="c.detail_ref"),
                ))
                context_keys.update(query_referenced_detail_keys(
                    candidates,
                    "EXISTS (SELECT 1 FROM context_compaction_candidates candidate "
                    "WHERE candidate.predecessor_result_detail_ref=c.detail_ref AND candidate.discarded_reason IS NULL)",
                ))
                context_keys.update(query_referenced_detail_keys(
                    candidates,
                    _SUMMARY_RESULT_REFERENCE.format(detail_ref="c.detail_ref"),
                ))
                context_keys.update(query_referenced_detail_keys(
                    candidates,
                    "EXISTS (SELECT 1 FROM context_compaction_candidates candidate "
                    "WHERE candidate.checkpoint_ns=? AND c.assembly_id='compaction-'||candidate.candidate_id "
                    "AND candidate.discarded_reason IS NULL "
                    "AND (candidate.applied_view_id IS NULL OR candidate.result_detail_ref=c.detail_ref))",
                    (checkpoint_ns,),
                ))
                remaining = tuple(
                    (key, ref) for key, ref in candidates if key not in context_keys
                )
                if remaining:
                    # activation provenance/lineage 不是 context assembly 的附属 detail，
                    # 必须由 activation catalog 自己的引用列保护。
                    require_resource_activation_schema(connection)
                    activation_keys = query_referenced_detail_keys(
                        remaining,
                        "EXISTS (SELECT 1 FROM resource_activation_snapshots AS s "
                        "WHERE s.session_id = c.session_id AND s.thread_id = c.thread_id "
                        "AND s.lineage_detail_ref = c.detail_ref AND s.payload_retired=0) OR EXISTS ("
                        "SELECT 1 FROM resource_activation_bindings AS b "
                        "WHERE b.session_id = c.session_id AND b.thread_id = c.thread_id "
                        "AND (b.snapshot_ref = c.detail_ref OR b.detail_ref = c.detail_ref)) OR "
                        + _APPLIED_RESOURCE_REFERENCE.format(detail_ref="c.detail_ref"),
                    )
                    context_keys.update(activation_keys)
                referenced.update(refs_by_key[key] for key in context_keys)
        except RolloutNotMaterializedError:
            return frozenset()
        return frozenset(referenced)

    def mark_context_plan_details_unavailable(
        self,
        session_id: str,
        thread_id: str,
        *,
        detail_refs: Iterable[DetailRef],
        checkpoint_ns: str = "",
    ) -> None:
        session_id = strict_text(session_id, field="mark_details_unavailable.session_id")
        thread_id = strict_text(thread_id, field="mark_details_unavailable.thread_id")
        checkpoint_ns = strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        keys: list[str] = []
        owners: dict[str, tuple[str, str]] = {}
        ref_by_key: dict[str, DetailRef] = {}
        for ref in detail_refs:
            if not isinstance(ref, DetailRef):
                raise TypeError("detail_refs 只能包含 DetailRef")
            key = detail_ref_key(ref)
            owners[key] = (ref.session_id, ref.thread_id)
            ref_by_key[key] = ref
            keys.append(key)
        refs = tuple(dict.fromkeys(keys))
        if not refs:
            return
        with self._storage.write_connection(session_id, thread_id, checkpoint_ns) as connection:
            if current_scope(connection) != (session_id, thread_id):
                raise ValueError("source-mismatch: detail GC owner 与 rollout catalog 不一致")
            for ref_session_id, ref_thread_id in owners.values():
                require_historical_scope(
                    connection, ref_session_id, ref_thread_id,
                    current_owner=(session_id, thread_id),
                )
            for key, ref in ref_by_key.items():
                row = connection.execute(
                    "SELECT session_id, thread_id, assembly_id, checkpoint_ns "
                    "FROM context_plan_details WHERE detail_ref = ?",
                    (key,),
                ).fetchone()
                if row != (ref.session_id, ref.thread_id, ref.assembly_id, checkpoint_ns):
                    raise RuntimeError("detail tombstone 目标缺失或 identity 不一致")
            # 候选扫描和实际 tombstone 之间可能发生 seal；在同一个写锁内
            # 重新检查，不能依赖 GC 调用方之前拿到的过期候选快照。
            protected = tuple(
                ref for ref in refs
                if _referenced(
                    connection, *owners[ref], checkpoint_ns, ref
                )
            )
            if any(ref.assembly_id == RESOURCE_BODY_OWNER for ref in ref_by_key.values()) and connection.execute(
                "SELECT 1 FROM executions WHERE outcome='unknown' LIMIT 1"
            ).fetchone() is not None:
                raise RuntimeError("detail-retention-protected: 正在执行的请求可能正在登记共享资源正文")
            if protected:
                raise RuntimeError(
                    "detail-retention-protected: committed context source 仍引用 detail: "
                    + ",".join(protected)
                )
            placeholders = ",".join("?" for _ in refs)
            result = connection.execute(
                "UPDATE context_plan_details SET status = 'unavailable', availability = 'unavailable', payload = NULL "
                f"WHERE checkpoint_ns = ? AND detail_ref IN ({placeholders})",
                (checkpoint_ns, *refs),
            )
            if result.rowcount != len(refs):
                raise RuntimeError("detail tombstone 目标缺失或 identity 不一致")
            connection.execute(
                "DELETE FROM context_plan_details AS detail WHERE checkpoint_ns=? "
                f"AND detail_ref IN ({placeholders}) AND (" + _RETIRED_DETAIL + ")",
                (checkpoint_ns, *refs),
            )
            connection.commit()
