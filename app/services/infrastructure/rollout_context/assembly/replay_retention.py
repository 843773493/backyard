"""保留普通对话续聊所需的一份完整请求。"""

from __future__ import annotations

import sqlite3

from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

# 与续聊 reader 使用相同的历史可见性和未派发控制来源资格。
UNDISPATCHED_CONTROL_REQUEST = (
    "COALESCE(assembly.outcome,'') IN ('cancelled','failed','interrupted') "
    "AND NOT EXISTS (SELECT 1 FROM model_calls call WHERE call.assembly_id=assembly.assembly_id) "
    "AND EXISTS (SELECT 1 FROM item_catalog item INDEXED BY item_catalog_semantic_index "
    "CROSS JOIN context_assembly_selections selected "
    "ON selected.ref_type='canonical_item' AND selected.ref_id=item.item_id "
    "AND selected.assembly_id=assembly.assembly_id WHERE item.semantic_kind='runtime_notice' "
    "AND selected.included=1 AND (item.execution_id=assembly.execution_id "
    "OR item.turn_scope='pending_next_turn')) "
)

LOCAL_ASSEMBLY_OR_VISIBLE_IMPORT = (
    "((assembly.session_id=? AND assembly.thread_id=?) OR assembly.model_call_id IN ("
    "SELECT json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
    "FROM context_view_items member JOIN item_catalog item ON item.item_id=member.item_id "
    "JOIN branches branch ON branch.head_view_id=member.view_id "
    "JOIN checkpoint_namespace_state namespace ON namespace.active_branch_id=branch.branch_id "
    "WHERE namespace.checkpoint_ns=? AND member.visible=1)) "
)


def excess_replay_assemblies(connection: sqlite3.Connection) -> tuple[str, ...]:
    """优先保留可续聊的普通请求，否则保留最近的已结清请求。"""
    owner = connection.execute("SELECT session_id,thread_id FROM database_meta WHERE singleton_id=1").fetchone()
    return tuple(row[0] for row in connection.execute(
        "WITH kept AS MATERIALIZED (SELECT COALESCE("
        "(SELECT assembly.rowid FROM context_assemblies assembly JOIN executions execution USING(execution_id) "
        "WHERE assembly.status='terminal' AND execution.outcome<>'unknown' AND assembly.replay_retired_at IS NULL "
        "AND assembly.snapshot_selection_policy<>'derived_request' "
        f"AND NOT ({UNDISPATCHED_CONTROL_REQUEST}) AND {LOCAL_ASSEMBLY_OR_VISIBLE_IMPORT} "
        "ORDER BY assembly.rowid DESC LIMIT 1), "
        "(SELECT recent.rowid FROM context_assemblies recent JOIN executions owner USING(execution_id) "
        "WHERE recent.status='terminal' AND owner.outcome<>'unknown' AND recent.replay_retired_at IS NULL "
        "ORDER BY recent.rowid DESC LIMIT 1)) AS rowid) "
        "SELECT assembly.assembly_id FROM context_assemblies assembly "
        "JOIN executions execution ON execution.execution_id=assembly.execution_id "
        "WHERE assembly.status='terminal' AND execution.outcome<>'unknown' "
        "AND assembly.replay_retired_at IS NULL "
        "AND assembly.rowid NOT IN (SELECT rowid FROM kept) "
        "AND NOT EXISTS (SELECT 1 FROM database_meta local JOIN executions active "
        "ON active.session_id=local.session_id AND active.thread_id=local.thread_id WHERE active.outcome='unknown') "
        "AND NOT EXISTS (SELECT 1 FROM context_epoch_transitions WHERE status='pending' "
        "AND reason IN ('rewind','compaction')) "
        "AND NOT EXISTS (SELECT 1 FROM retention_refs WHERE status='active' AND reference_kind='derived_input') "
        "AND NOT EXISTS (SELECT 1 FROM retention_refs ref "
        "JOIN context_compaction_candidates candidate ON candidate.candidate_id=ref.reference_id "
        "WHERE ref.status='active' AND ref.reference_kind='compaction_candidate' "
        "AND candidate.result_detail_ref IS NULL "
        "AND (json_extract(candidate.manifest_json,'$.source_assembly_id')=assembly.assembly_id "
        "OR EXISTS (SELECT 1 FROM storage_commits admission WHERE admission.subject_id=execution.execution_id "
        "AND admission.commit_kind='execution_admission' AND admission.idempotency_key='internal-admission:'||"
        "execution.admission_idempotency_key AND json_extract(admission.metadata_json,"
        "'$.request_input.reference.task_id')=candidate.task_id))) "
        "ORDER BY assembly.rowid LIMIT 32", (*owner, ""),
    ))


def replay_evidence_ordinals(
    connection: sqlite3.Connection, *, assembly_id: str,
) -> frozenset[int]:
    """留下历史消费者所需的选择，沿原 ordinal 保留锚点与来源位置。"""
    return frozenset(ordinal for (ordinal,) in connection.execute(
        "WITH selections AS MATERIALIZED (SELECT assembly_id,plan_ordinal,ref_type,ref_id,detail_ref,"
        "source_cut_item_id,contribution_id,source_revision "
        "FROM context_assembly_selections WHERE assembly_id=? AND included=1), "
        "dispatch_marks AS MATERIALIZED (SELECT context_notice_projection AS projection "
        "FROM model_calls WHERE assembly_id=? AND context_notice_projection IS NOT NULL), "
        "marked AS (SELECT CAST(mark.value->>0 AS INTEGER) AS plan_ordinal "
        "FROM dispatch_marks CROSS JOIN json_each(projection,'$[2]') mark) "
        "SELECT selected.plan_ordinal FROM selections selected "
        "WHERE selected.ref_type NOT IN ('canonical_item','tool_set','request_only') "
        "OR (selected.ref_type<>'request_only' AND selected.detail_ref IS NOT NULL) "
        "UNION SELECT plan_ordinal FROM marked "
        "UNION SELECT selected.plan_ordinal FROM selections selected "
        "JOIN context_assembly_contributions contribution USING(assembly_id,contribution_id) "
        "WHERE selected.ref_type='request_only' AND ("
        "json_extract(contribution.binding_manifest_json,'$.source_binding.summary_result_ref') IS NOT NULL "
        "OR contribution.source_kind='runtime_state') "
        "UNION SELECT selected.plan_ordinal FROM selections selected "
        "JOIN context_assemblies assembly USING(assembly_id) "
        "JOIN item_catalog item ON item.item_id=selected.ref_id AND selected.ref_type='canonical_item' "
        "LEFT JOIN turn_records turn ON turn.turn_id=assembly.turn_id "
        "WHERE item.semantic_kind IN ('runtime_notice','task_input') "
        "OR (item.item_id=turn.root_input_item_id AND EXISTS ("
        "SELECT 1 FROM selections notice CROSS JOIN item_catalog source ON source.item_id=notice.ref_id "
        "WHERE notice.ref_type='canonical_item' AND notice.plan_ordinal<selected.plan_ordinal "
        "AND source.semantic_kind='runtime_notice' AND source.turn_scope='pending_next_turn')) "
        "OR EXISTS (SELECT 1 FROM dispatch_marks marks WHERE marks.projection->>1=item.item_id) "
        "OR EXISTS (SELECT 1 FROM item_resource_references resource "
        "WHERE resource.item_id=item.item_id AND resource.resource_kind='attachment') "
        "OR EXISTS (SELECT 1 FROM selections source WHERE source.source_cut_item_id=item.item_id) "
        "OR EXISTS (SELECT 1 FROM execution_steers steer WHERE steer.item_id=item.item_id "
        "AND steer.assembly_id=assembly.assembly_id AND steer.status='applied')",
        (assembly_id, assembly_id),
    ))


def prune_retired_assembly_selection(
    connection: sqlite3.Connection, assembly_id: str, evidence_ordinals: frozenset[int],
) -> None:
    """沿封存序号保留真实派发标记、业务回执和必需的 Fork 锚点。"""
    connection.execute(
        "DELETE FROM context_assembly_selection_uses "
        "WHERE seal_sequence=(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=?) "
        "AND plan_ordinal NOT IN (SELECT value FROM json_each(?))",
        (assembly_id, canonical_json_text(sorted(evidence_ordinals))),
    )
    connection.execute(
        "DELETE FROM context_assembly_contribution_uses AS used "
        "WHERE used.seal_sequence=(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM context_assembly_contribution_descriptions source "
        "WHERE source.description_id=used.description_id AND ("
        "EXISTS (SELECT 1 FROM context_assembly_selections selected WHERE selected.assembly_id=? "
        "AND selected.contribution_id=source.contribution_id) "
        "OR EXISTS (SELECT 1 FROM context_contributions registered "
        "WHERE registered.contribution_id=source.contribution_id AND registered.source_revision=source.source_revision "
        "AND registered.replacement_policy='replaceable')))",
        (assembly_id, assembly_id),
    )
