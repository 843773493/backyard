"""保持续聊所需的前驱选集和来源，按实际引用退役请求。"""

from __future__ import annotations

import sqlite3

from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

# 资源派生版本就是语义载荷的 JCS 摘要。只沿实际采用的来源锚点关联同一
# owner 的共享正文；请求自身的 request_source 和激活树仍可独立释放。
APPLIED_RESOURCE_BODIES = f"""
SELECT assembly.assembly_id, selected.plan_ordinal, body.detail_ref, body.checkpoint_ns
FROM context_assembly_explicit_selections selected
JOIN context_assemblies assembly USING(assembly_id)
JOIN context_assembly_contributions source USING(assembly_id,contribution_id)
JOIN context_plan_details body
  ON body.session_id=assembly.session_id AND body.thread_id=selected.ref_thread_id
  AND body.source_revision=COALESCE(json_extract(source.binding_manifest_json,'$.source_binding.rendered_revision'),
                                    selected.source_revision)
WHERE selected.ref_type='request_only' AND selected.included=1 AND selected.availability='available'
  AND selected.ref_thread_id=assembly.thread_id AND selected.source_cut_position_kind IS NOT NULL
  AND assembly.snapshot_selection_policy<>'derived_request' AND assembly.status IN ('sealed','terminal')
  AND body.assembly_id='{RESOURCE_BODY_OWNER}' AND body.detail_kind='resource_activation_payload'
"""

# 未登记就关闭的请求和所有尝试均确认未发的请求，不能挤掉最后一个可用前驱。
CLOSED_UNSENT_REQUEST = (
    "NOT EXISTS (SELECT 1 FROM model_calls call WHERE call.assembly_id=assembly.assembly_id "
    "AND call.provider_received IS NOT 0) AND ("
    "(assembly.status='terminal' AND assembly.outcome='interrupted') "
    "OR EXISTS (SELECT 1 FROM model_calls call WHERE call.assembly_id=assembly.assembly_id "
    "AND call.provider_received=0))"
)

# 首次派发与原请求重试共用一份封存。启动登记和调用结局均不能证明私有输入已送达。
UNDISPATCHED_CONTROL_REQUEST = (
    "NOT EXISTS (SELECT 1 FROM model_calls call WHERE call.assembly_id=assembly.assembly_id "
    "AND call.provider_received=1) "
    "AND EXISTS (SELECT 1 FROM item_catalog item INDEXED BY item_catalog_semantic_index "
    "CROSS JOIN context_assembly_explicit_selections selected "
    "ON selected.ref_type='canonical_item' AND selected.ref_id=item.item_id "
    "AND selected.assembly_id=assembly.assembly_id WHERE item.semantic_kind='runtime_notice' "
    "AND selected.included=1 AND (item.execution_id=assembly.execution_id "
    "OR item.turn_scope='pending_next_turn')) "
)

# 候选按封存顺序倒查。只沿本调用输出或空完成的根反查页归属，不物化整个历史视图。
LOCAL_ASSEMBLY_OR_VISIBLE_IMPORT = f"""
    ((assembly.session_id=? AND assembly.thread_id=?) OR EXISTS (
        SELECT 1 FROM checkpoint_namespace_state namespace
        CROSS JOIN branches branch ON branch.branch_id=namespace.active_branch_id
        CROSS JOIN context_views view ON view.view_id=branch.head_view_id
        CROSS JOIN context_membership_items member INDEXED BY membership_items_identity
        CROSS JOIN context_block_page_entries entry ON entry.block_id=member.block_id
        WHERE namespace.checkpoint_ns=? AND member.visible=1 AND member.item_sequence IN (
            SELECT output.item_sequence FROM item_catalog output INDEXED BY item_catalog_model_tool_index
            WHERE json_extract(output.projection_manifest_json,'$.projection_identity.model_call_id')=+assembly.model_call_id
            UNION ALL
            SELECT root.item_sequence FROM turn_records turn
            CROSS JOIN item_catalog root ON root.item_id=turn.root_input_item_id
            WHERE turn.turn_id=assembly.turn_id AND turn.status='completed_empty'
              AND turn.last_execution_id=assembly.execution_id AND root.turn_scope='turn_root'
              AND assembly.rowid=(
                  SELECT empty.rowid FROM context_assemblies empty
                  WHERE empty.turn_id=turn.turn_id AND empty.execution_id=turn.last_execution_id
                    AND empty.status='terminal' AND empty.snapshot_selection_policy<>'derived_request'
                  ORDER BY empty.rowid DESC LIMIT 1)
        ) AND {page_in_set_sql("entry", "view.block_set_sequence")}
    ))
"""


def excess_replay_assemblies(
    connection: sqlite3.Connection, *, derived_sources: set[str],
) -> tuple[str, ...]:
    """在批次截断前排除派生引用和续聊所需的请求。"""
    owner = connection.execute("SELECT session_id,thread_id FROM database_meta WHERE singleton_id=1").fetchone()
    return tuple(row[0] for row in connection.execute(
        "WITH kept AS MATERIALIZED (SELECT COALESCE("
        "(SELECT assembly.rowid FROM context_assemblies assembly JOIN executions execution USING(execution_id) "
        "WHERE assembly.status='terminal' AND execution.outcome<>'unknown' AND assembly.replay_retired_at IS NULL "
        "AND assembly.snapshot_selection_policy<>'derived_request' "
        f"AND NOT ({CLOSED_UNSENT_REQUEST}) AND NOT ({UNDISPATCHED_CONTROL_REQUEST}) "
        f"AND {LOCAL_ASSEMBLY_OR_VISIBLE_IMPORT} "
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
        "AND assembly.assembly_id NOT IN (SELECT value FROM json_each(?)) "
        "AND NOT EXISTS (SELECT 1 FROM retention_refs ref "
        "JOIN context_compaction_candidates candidate ON candidate.candidate_id=ref.reference_id "
        "WHERE ref.status='active' AND ref.reference_kind='compaction_candidate' "
        "AND candidate.result_detail_ref IS NULL "
        "AND (json_extract(candidate.manifest_json,'$.source_assembly_id')=assembly.assembly_id "
        "OR EXISTS (SELECT 1 FROM storage_commits admission WHERE admission.subject_id=execution.execution_id "
        "AND admission.commit_kind='execution_admission' AND admission.idempotency_key='internal-admission:'||"
        "execution.admission_idempotency_key AND json_extract(admission.metadata_json,"
        "'$.request_input.reference.task_id')=candidate.task_id))) "
        "ORDER BY assembly.rowid LIMIT 32", (*owner, "", canonical_json_text(sorted(derived_sources))),
    ))


def replay_evidence_ordinals(
    connection: sqlite3.Connection, *, assembly_id: str,
) -> frozenset[int]:
    """留下历史消费者所需的选择，沿原 ordinal 保留锚点与来源位置。"""
    return frozenset(ordinal for (ordinal,) in connection.execute(
        "WITH selections AS MATERIALIZED (SELECT assembly_id,plan_ordinal,ref_type,ref_id,detail_ref,"
        "source_cut_item_id,source_cut_position_kind,contribution_id,source_revision "
        "FROM context_assembly_explicit_selections WHERE assembly_id=? AND included=1), "
        "dispatch_marks AS MATERIALIZED (SELECT context_notice_projection AS projection "
        "FROM model_calls WHERE assembly_id=? AND context_notice_projection IS NOT NULL), "
        "marked AS (SELECT CAST(mark.value->>0 AS INTEGER) AS plan_ordinal "
        "FROM dispatch_marks CROSS JOIN json_each(projection,'$[2]') mark) "
        "SELECT selected.plan_ordinal FROM selections selected "
        "WHERE selected.ref_type NOT IN ('canonical_item','tool_set','request_only') "
        "OR selected.source_cut_position_kind IS NOT NULL "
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
        "EXISTS (SELECT 1 FROM context_assembly_explicit_selections selected WHERE selected.assembly_id=? "
        "AND selected.contribution_id=source.contribution_id) "
        "OR EXISTS (SELECT 1 FROM context_contributions registered "
        "WHERE registered.contribution_id=source.contribution_id AND registered.source_revision=source.source_revision "
        "AND registered.replacement_policy='replaceable')))",
        (assembly_id, assembly_id),
    )
