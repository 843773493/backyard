"""从已派发请求索引读取内部提示标记；不读取提示正文或 assembly 快照。"""

import sqlite3
from time import thread_time
from typing import Literal, NamedTuple

from app.domain.session_catalog import SharedForkSegment
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    TURN_COORDINATE_LOCATION_SQL,
)


class ContextNoticeMetadata(NamedTuple):
    item_id: str | None
    item_sequence: int | None
    logical_item_ordinal: int | None
    created_at: str
    source_id: str
    kind: str
    model_call_id: str
    turn_id: str | None
    execution_id: str
    before_item_id: str | None
    assembly_id: str
    contribution_id: str | None
    session_id: str
    thread_id: str
    source_revision: str | None
    content_length: int
    availability: str
    anchor: str
    anchor_ordinal: int | None
    plan_ordinal: int
    call_order: int
    call_upper_bound: int
    source_tracking_at_seal: Literal["tracked", "untracked"] | None
    truncated: bool = False


def context_notice_metadata(
    connection: sqlite3.Connection, view_id: str, *, turn_ids: list[str],
    execution_ids: list[str], limit: int = 128,
    after: tuple[int, int] = (0, -1), call_upper_bound: int | None = None,
    model_call_id: str | None = None, anchor: str | None = None,
    through_model_call_id: str | None = None,
    frozen_segment: SharedForkSegment | None = None,
) -> list[ContextNoticeMetadata]:
    if not turn_ids and not execution_ids:
        return []
    # 历史只展开本次派发冻结的标记序号，再按当前 view 读取其可见锚点。
    parameters: dict[str, str | int | None] = {
        "view_id": view_id, "limit": limit + 1,
        "after_call": after[0], "after_plan": after[1], "call_upper_bound": call_upper_bound,
        "model_call_id": model_call_id, "anchor": anchor,
        "through_model_call_id": through_model_call_id or model_call_id,
        "context_cutoff": frozen_segment.context_cutoff if frozen_segment else None,
        "commit_cutoff": frozen_segment.commit_cutoff if frozen_segment else None,
        "checkpoint_id": frozen_segment.checkpoint_id if frozen_segment else None,
    }
    parameters.update({f"turn_{index}": value for index, value in enumerate(turn_ids)})
    parameters.update({f"execution_{index}": value for index, value in enumerate(execution_ids)})
    turn_slots = ",".join(f":turn_{index}" for index in range(len(turn_ids)))
    execution_slots = ",".join(f":execution_{index}" for index in range(len(execution_ids)))
    scope = []
    if turn_ids:
        scope.append(f"execution.turn_id IN ({turn_slots})")
    if execution_ids:
        scope.append(f"execution.execution_id IN ({execution_slots})")
    # 同步 SQLite 查询消耗本线程的预算，进程调度等待不计入 SQL 工作量。
    deadline = thread_time() + 1.0
    connection.set_progress_handler(lambda: int(thread_time() >= deadline), 1000)
    try:
        call_scope = f"({' OR '.join(scope)})"
        if model_call_id is not None:
            call_scope += " AND call.model_call_id=:model_call_id"
        call_candidates = _NOTICE_CALL_CANDIDATES.format(scope=call_scope)
        # 没有派发标记时，按本页执行身份判断即可。只有存在标记才展开视图、选集和锚点。
        if connection.execute(_NOTICE_CALL_BOUNDS + "SELECT 1 " + call_candidates + " LIMIT 1", parameters).fetchone() is None:
            return []
        rows = connection.execute(_notice_query(call_candidates, frozen=frozen_segment is not None), parameters).fetchall()
        result = [ContextNoticeMetadata(*row) for row in rows[:limit]]
        if len(rows) > limit:
            result[-1] = result[-1]._replace(truncated=True)
        return result
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT and thread_time() >= deadline:
            raise TimeoutError("上下文标记查询超出 SQLite 执行预算") from error
        raise
    finally:
        connection.set_progress_handler(None, 0)


def freeze_context_notice_projection(
    connection: sqlite3.Connection, model_call_id: str, view_id: str | None,
) -> None:
    """实际派发时冻结来源变化和输入锚点，历史翻页按原引用点读。"""
    row = connection.execute(_FREEZE_NOTICES, {"call": model_call_id, "view_id": view_id}).fetchone()
    if row is None:
        return
    connection.execute(
        "UPDATE model_calls SET context_notice_projection=? WHERE model_call_id=?",
        (row[0], model_call_id),
    )


# 相邻派发而非任意曾经用过的版本，保留 A→B→A 的最后一次变化。
# Fork 只对本地已导入前驱的具名来源忽略引用归属变化，正文和版本仍须相同。
_FREEZE_NOTICES = """
    WITH current_call AS MATERIALIZED (
        SELECT call.assembly_id, call.thread_id, owner.turn_id,
            (SELECT previous.assembly_id FROM model_calls previous
             JOIN executions owner ON owner.execution_id=previous.execution_id
             WHERE previous.rowid<call.rowid
               AND previous.dispatch_state IN ('dispatched','completed','failed')
               AND (EXISTS (SELECT 1 FROM context_view_turns visible
                            WHERE visible.view_id=:view_id AND visible.turn_id=owner.turn_id)
                    OR (owner.turn_id IS NULL AND EXISTS (
                        SELECT 1 FROM item_catalog carrier CROSS JOIN context_view_items member
                        WHERE carrier.execution_id=owner.execution_id AND member.item_id=carrier.item_id
                          AND member.view_id=:view_id AND member.visible=1)))
             ORDER BY previous.rowid DESC LIMIT 1) AS previous_assembly_id,
            NOT EXISTS (
                SELECT 1 FROM executions earlier_owner CROSS JOIN model_calls earlier
                ON earlier.execution_id=earlier_owner.execution_id
                WHERE earlier_owner.turn_id=owner.turn_id AND earlier.rowid<call.rowid
                AND earlier.dispatch_state IN ('dispatched','completed','failed')
            ) AS first_in_turn
        FROM model_calls call CROSS JOIN executions owner USING(execution_id)
        WHERE call.model_call_id=:call AND call.dispatch_state IN ('dispatched','completed','failed')
          AND NOT EXISTS (
              SELECT 1 FROM model_calls retry WHERE retry.assembly_id=call.assembly_id
              AND retry.rowid<call.rowid AND retry.dispatch_state IN ('dispatched','completed','failed')
          )
    ), page_contributions AS MATERIALIZED (
        SELECT assembly.assembly_id,uses.contribution_ordinal,description.contribution_id,
               description.contribution_kind,
               json_extract(description.binding_manifest_json,'$.source_binding.source_ref') AS bound_source_id
        FROM (SELECT assembly_id FROM current_call
              UNION SELECT previous_assembly_id FROM current_call WHERE previous_assembly_id IS NOT NULL) chosen
        CROSS JOIN context_assemblies assembly USING(assembly_id)
        CROSS JOIN context_assembly_contribution_uses uses USING(seal_sequence)
        JOIN context_assembly_contribution_descriptions description USING(description_id)
    ), candidates AS MATERIALIZED (
        SELECT selected.*, call.previous_assembly_id, call.thread_id AS current_thread_id,
               source.contribution_ordinal,
               source.bound_source_id,
               COALESCE(source.bound_source_id,source.contribution_id) AS source_id
        FROM current_call call CROSS JOIN context_assembly_selections selected USING(assembly_id)
        LEFT JOIN item_catalog item ON selected.ref_type='canonical_item' AND item.item_id=selected.ref_id
        LEFT JOIN page_contributions source
          ON source.assembly_id=selected.assembly_id AND source.contribution_id=selected.contribution_id
        WHERE selected.included=1 AND selected.protection='public'
          AND ((selected.ref_type='canonical_item' AND (
                item.semantic_kind='runtime_notice' OR (item.semantic_kind='task_input'
                  AND item.turn_id=call.turn_id AND item.turn_scope='turn_root' AND call.first_in_turn)))
               OR (selected.ref_type='request_only'
                   AND source.contribution_kind IN ('prompt','notice','csm_protocol_update','overlay_base','overlay_delta')))
    ), changes AS (
        SELECT candidate.plan_ordinal,candidate.contribution_ordinal FROM candidates candidate
        WHERE (candidate.ref_type='canonical_item' OR NOT EXISTS (
            SELECT 1 FROM candidates later WHERE later.ref_type='request_only'
              AND later.source_id=candidate.source_id AND later.base_delta_role=candidate.base_delta_role
              AND later.plan_ordinal>candidate.plan_ordinal
        ))
        AND NOT EXISTS (
            SELECT 1 FROM context_assembly_selections prior
            JOIN context_assemblies predecessor ON predecessor.assembly_id=prior.assembly_id
            LEFT JOIN page_contributions source
              ON source.assembly_id=prior.assembly_id AND source.contribution_id=prior.contribution_id
            WHERE prior.assembly_id=candidate.previous_assembly_id AND prior.included=1
              AND prior.ref_type=candidate.ref_type
              AND (prior.ref_thread_id=candidate.ref_thread_id OR (
                   candidate.ref_type='request_only' AND candidate.bound_source_id IS NOT NULL
                   AND source.bound_source_id=candidate.bound_source_id
                   AND candidate.ref_thread_id=candidate.current_thread_id
                   AND prior.ref_thread_id=predecessor.thread_id AND EXISTS (
                       SELECT 1 FROM history_namespace_bindings frozen
                       WHERE frozen.session_id=predecessor.session_id AND frozen.thread_id=predecessor.thread_id)))
              AND (candidate.ref_type='canonical_item' AND prior.ref_id=candidate.ref_id
                   OR candidate.ref_type='request_only' AND prior.base_delta_role=candidate.base_delta_role
                     AND COALESCE(source.bound_source_id,source.contribution_id)=candidate.source_id
                     AND NOT EXISTS (
                       SELECT 1 FROM context_assembly_selections later
                       JOIN page_contributions next_source
                         ON next_source.assembly_id=later.assembly_id AND next_source.contribution_id=later.contribution_id
                       WHERE later.assembly_id=prior.assembly_id AND later.included=1
                         AND later.ref_type='request_only' AND later.base_delta_role=prior.base_delta_role
                         AND later.plan_ordinal>prior.plan_ordinal
                         AND COALESCE(next_source.bound_source_id,next_source.contribution_id)=candidate.source_id))
              AND prior.source_revision IS candidate.source_revision
              AND prior.content_hash IS candidate.content_hash
          )
    ), ordinals AS (
        SELECT json_group_array(json_array(plan_ordinal,contribution_ordinal)) AS value
        FROM (SELECT * FROM changes ORDER BY plan_ordinal)
    )
    SELECT json_array(CASE WHEN call.first_in_turn THEN (
               SELECT selection.plan_ordinal FROM turn_records turn CROSS JOIN context_assembly_selections selection
               WHERE turn.turn_id=call.turn_id AND selection.assembly_id=call.assembly_id
                 AND selection.ref_type='canonical_item' AND selection.ref_id=turn.root_input_item_id
                 AND selection.ref_thread_id=call.thread_id AND selection.included=1
           ) END,
           (SELECT position.item_id FROM context_assembly_selections input CROSS JOIN context_view_items position
            WHERE input.assembly_id=call.assembly_id AND input.included=1 AND input.ref_type='canonical_item'
              AND position.item_id=input.ref_id AND position.view_id=:view_id AND position.visible=1
            ORDER BY position.logical_item_ordinal DESC LIMIT 1),
           json(ordinals.value))
    FROM current_call call CROSS JOIN ordinals WHERE ordinals.value<>'[]'
    """


_NOTICE_CALL_BOUNDS = """
    WITH bounds AS (
        SELECT COALESCE(:call_upper_bound, CASE WHEN :through_model_call_id IS NULL THEN
            (SELECT MAX(rowid) FROM model_calls WHERE dispatch_state IN ('dispatched','completed','failed'))
            ELSE (SELECT rowid FROM model_calls WHERE model_call_id=:through_model_call_id
                  AND dispatch_state IN ('dispatched','completed','failed')) END) AS upper_bound
    )
    """

_NOTICE_CALL_CANDIDATES = """
        FROM bounds CROSS JOIN executions execution CROSS JOIN model_calls call INDEXED BY model_calls_context_notices
          ON call.execution_id=execution.execution_id
        WHERE {scope} AND call.rowid BETWEEN :after_call AND bounds.upper_bound
          AND call.context_notice_projection IS NOT NULL
          AND call.dispatch_state IN ('dispatched','completed','failed')
    """


def frozen_assembly_is_visible(
    connection: sqlite3.Connection, segment: SharedForkSegment, assembly_id: str,
) -> bool:
    """正文和历史标记通过同一个冻结模型调用证据准入。"""
    return connection.execute(
        "SELECT 1 FROM model_calls call WHERE call.assembly_id=:assembly_id "
        "AND call.dispatch_state IN ('dispatched','completed','failed') "
        + frozen_model_call_evidence("call") + " LIMIT 1",
        {
            "assembly_id": assembly_id,
            "view_id": segment.view_id,
            "context_cutoff": segment.context_cutoff,
            "commit_cutoff": segment.commit_cutoff,
            "checkpoint_id": segment.checkpoint_id,
        },
    ).fetchone() is not None


def first_frozen_execution_call(
    connection: sqlite3.Connection, segment: SharedForkSegment, execution_id: str,
) -> str | None:
    """根输入定位原调用时不借用截点以后才出现的结果。"""
    row = connection.execute(
        "SELECT call.model_call_id FROM model_calls call WHERE call.execution_id=:execution_id "
        "AND call.dispatch_state IN ('dispatched','completed','failed') "
        + frozen_model_call_evidence("call") + " ORDER BY call.attempt LIMIT 1",
        {
            "execution_id": execution_id,
            "view_id": segment.view_id,
            "context_cutoff": segment.context_cutoff,
            "commit_cutoff": segment.commit_cutoff,
            "checkpoint_id": segment.checkpoint_id,
        },
    ).fetchone()
    return row[0] if row is not None else None


def frozen_model_call_evidence(call: Literal["call", "previous"]) -> str:
    # 封存必须已被冻结成员证实，或由原 checkpoint 绑定无输出任务的请求。
    return f"""
        AND (EXISTS (
            SELECT 1 FROM item_catalog output INDEXED BY item_catalog_model_tool_index
            JOIN context_view_items member ON member.view_id=:view_id AND member.item_id=output.item_id
                AND member.source_kind='canonical' AND member.visible=1
                AND member.context_selected=1 AND member.context_ordinal<=:context_cutoff
            JOIN storage_commits committed ON committed.commit_id=output.commit_id AND committed.status='committed'
                AND committed.commit_id<=:commit_cutoff
            WHERE json_extract(output.projection_manifest_json,'$.projection_identity.model_call_id')=+{call}.model_call_id
                AND output.execution_id={call}.execution_id AND output.status='completed' AND output.wire_role='assistant'
        ) OR EXISTS (
            SELECT 1 FROM checkpoints cp
            JOIN checkpoint_context_source_snapshots source USING(checkpoint_id)
            JOIN turn_records turn ON turn.last_execution_id={call}.execution_id AND turn.status='completed_empty'
                AND turn.session_id={call}.session_id AND turn.thread_id={call}.thread_id
            JOIN context_view_items root ON root.view_id=:view_id AND root.item_id=turn.root_input_item_id
                AND root.visible=1 AND root.context_selected=1 AND root.context_ordinal<=:context_cutoff
            JOIN item_catalog input ON input.item_id=root.item_id AND input.commit_id<=:commit_cutoff
            WHERE cp.checkpoint_id=:checkpoint_id AND cp.commit_id<=:commit_cutoff
                AND source.source_assembly_id={call}.assembly_id
                AND source.session_id={call}.session_id AND source.thread_id={call}.thread_id
                AND EXISTS (
                    SELECT 1 FROM storage_commits terminal WHERE terminal.commit_kind='terminal_convergence'
                        AND terminal.subject_id=turn.turn_id AND terminal.status='committed'
                        AND terminal.idempotency_key='terminal:'||turn.turn_id||':'||{call}.execution_id||':completed_empty'
                        AND terminal.outcome='completed_empty' AND terminal.commit_id<=:commit_cutoff
                )
        ))
    """


def _notice_query(call_candidates: str, *, frozen: bool) -> str:
    root_location = TURN_COORDINATE_LOCATION_SQL.format(
        view_set="(SELECT turn_set_sequence FROM context_views WHERE view_id=:view_id)",
        turn_ordinal="(SELECT turn_ordinal FROM turns WHERE turn_id=call.turn_id)",
    )
    call_proof = frozen_model_call_evidence("call") if frozen else ""
    return _NOTICE_CALL_BOUNDS + """
    , page_calls AS MATERIALIZED (
        SELECT call.rowid AS call_order, call.model_call_id, call.assembly_id,
            bounds.upper_bound AS call_upper_bound,
            call.session_id, call.thread_id, execution.execution_id, execution.turn_id,
            call.created_at, call.context_notice_projection
    """ + call_candidates + call_proof + """
          AND (EXISTS (SELECT 1 FROM context_view_turns visible
                       JOIN context_view_items root ON root.view_id=visible.view_id
                         AND root.item_id=visible.root_input_item_id AND root.visible=1
                       WHERE visible.view_id=:view_id AND visible.turn_id=execution.turn_id)
               OR (execution.turn_id IS NULL AND EXISTS (
                   SELECT 1 FROM item_catalog carrier CROSS JOIN context_view_items member
                   WHERE carrier.execution_id=execution.execution_id AND member.item_id=carrier.item_id
                     AND member.view_id=:view_id AND member.visible=1)))
    ), candidates AS (
        SELECT call.*, selected.plan_ordinal, selected.contribution_id, selected.source_revision,
            COALESCE(selected.content_length, item.payload_length) AS content_length,
            CASE WHEN selected.ref_type='request_only' AND selected.detail_ref IS NULL
                 AND assembly.replay_retired_at IS NOT NULL THEN 'unavailable'
                 ELSE selected.availability END AS availability,
            json_extract(source.binding_manifest_json,'$.source_tracking_at_seal') AS source_tracking_at_seal,
            item.item_id, item.item_sequence,
            CASE WHEN selected.ref_type='canonical_item'
                 THEN json_extract(item.producer_ref_json,'$.producer_id')
                 ELSE COALESCE(json_extract(source.binding_manifest_json,'$.source_binding.source_ref'),
                               source.contribution_id) END AS source_id,
            CASE WHEN selected.ref_type='canonical_item'
                 THEN COALESCE(json_extract(item.projection_manifest_json,
                   '$.extensions."backyard.checkpoint.annotations".value.structured_prompt_kind'),
                   CASE WHEN item.semantic_kind='task_input' THEN 'task_input' ELSE 'runtime_notice' END)
                 ELSE source.source_kind END AS kind
        FROM page_calls call CROSS JOIN json_each(call.context_notice_projection, '$[2]') mark
        CROSS JOIN context_assemblies assembly ON assembly.assembly_id=call.assembly_id
        CROSS JOIN context_assembly_selections selected
          ON selected.assembly_id=call.assembly_id AND selected.plan_ordinal=json_extract(mark.value,'$[0]')
        LEFT JOIN item_catalog item ON selected.ref_type='canonical_item' AND item.item_id=selected.ref_id
        LEFT JOIN context_assembly_contribution_uses uses ON uses.seal_sequence=assembly.seal_sequence
          AND uses.contribution_ordinal=json_extract(mark.value,'$[1]')
        LEFT JOIN context_assembly_contribution_descriptions source ON source.description_id=uses.description_id
        WHERE (call.call_order,selected.plan_ordinal)>(:after_call,:after_plan)
          AND selected.included=1 AND selected.protection='public'
          AND (item.item_id IS NULL OR EXISTS (
               SELECT 1 FROM context_view_items member WHERE member.view_id=:view_id AND member.item_id=item.item_id
                 AND member.visible=1 AND (:context_cutoff IS NULL OR (member.context_selected=1
                   AND member.context_ordinal<=:context_cutoff AND item.commit_id<=:commit_cutoff))))
    ), anchors AS MATERIALIZED (
        SELECT call.model_call_id, root_item.item_id AS root_input_item_id,
            (SELECT member.logical_item_ordinal FROM context_view_items member
             WHERE member.view_id=:view_id AND member.item_id=root_item.item_id AND member.visible=1) AS root_ordinal,
            (SELECT output.item_id FROM item_catalog output INDEXED BY item_catalog_model_tool_index
             JOIN context_view_items position ON position.item_id=output.item_id
               AND position.view_id=:view_id AND position.visible=1
               AND (:context_cutoff IS NULL OR position.context_selected=1 AND position.context_ordinal<=:context_cutoff)
             WHERE json_extract(output.projection_manifest_json,'$.projection_identity.model_call_id')=+call.model_call_id
               AND (:commit_cutoff IS NULL OR output.commit_id<=:commit_cutoff)
             ORDER BY position.logical_item_ordinal LIMIT 1) AS output_id,
            (SELECT position.logical_item_ordinal+1 FROM context_view_items position
             WHERE position.item_id=json_extract(call.context_notice_projection,'$[1]')
               AND position.view_id=:view_id AND position.visible=1) AS input_end
        FROM (SELECT DISTINCT model_call_id FROM candidates) changed
        JOIN page_calls call ON call.model_call_id=changed.model_call_id
        LEFT JOIN context_turn_page_coordinates root ON (root.page_id,root.turn_ordinal)=""" + root_location + """
        LEFT JOIN item_catalog root_item ON root_item.item_sequence=root.root_item_sequence
    ), positioned AS (
        SELECT candidate.*, anchor.root_input_item_id, anchor.root_ordinal, anchor.output_id,
            anchor.input_end, anchor.root_ordinal IS NOT NULL AND candidate.plan_ordinal<=json_extract(candidate.context_notice_projection,'$[0]') AS leads_user
        FROM candidates candidate JOIN anchors anchor ON anchor.model_call_id=candidate.model_call_id
    )
    SELECT candidate.item_id,candidate.item_sequence,
        (SELECT member.logical_item_ordinal FROM context_view_items member
         WHERE member.view_id=:view_id AND member.item_id=candidate.item_id),
        candidate.created_at,candidate.source_id,candidate.kind,
        candidate.model_call_id,candidate.turn_id,candidate.execution_id,
        CASE WHEN candidate.leads_user THEN candidate.root_input_item_id ELSE candidate.output_id END,
        candidate.assembly_id,candidate.contribution_id,candidate.session_id,candidate.thread_id,
        candidate.source_revision,candidate.content_length,candidate.availability,
        CASE WHEN candidate.leads_user THEN 'before_user_message' ELSE 'before_model_call' END AS notice_anchor,
        CASE WHEN candidate.leads_user THEN candidate.root_ordinal ELSE COALESCE(
               candidate.input_end, candidate.root_ordinal+1,
               (SELECT MIN(position.logical_item_ordinal) FROM item_catalog carrier
                CROSS JOIN context_view_items position WHERE carrier.execution_id=candidate.execution_id
                  AND position.item_id=carrier.item_id AND position.view_id=:view_id AND position.visible=1)) END,
        candidate.plan_ordinal,candidate.call_order,candidate.call_upper_bound,candidate.source_tracking_at_seal
    FROM positioned candidate
    WHERE (:anchor IS NULL OR notice_anchor=:anchor)
    ORDER BY candidate.call_order,candidate.plan_ordinal LIMIT :limit
    """
