"""原历史按业务时间 seek，候选预算在成员资格过滤之前生效。"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic

from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    is_view_ancestor,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    read_last_visible_ordinal,
)


def history_time_bounds(connection: sqlite3.Connection, view_id: str) -> tuple[int, int, int]:
    item_upper, commit_upper = connection.execute(
        "SELECT last_item_sequence,last_commit_id FROM database_meta WHERE singleton_id=1",
    ).fetchone()
    visible_upper = read_last_visible_ordinal(connection, view_id)
    return item_upper, commit_upper, -1 if visible_upper is None else visible_upper


def history_view_retained(
    connection: sqlite3.Connection, *, view_id: str, active_view_id: str, branch_id: str,
) -> bool:
    # 回退另建 branch；只读重放的 view 不在实际 head 的祖先链。
    row = connection.execute("SELECT branch_id FROM context_views WHERE view_id=?", (view_id,)).fetchone()
    return row == (branch_id,) and is_view_ancestor(connection, view_id, active_view_id)


@contextmanager
def history_time_read_budget(connection: sqlite3.Connection, deadline: float) -> Iterator[None]:
    expired = False

    def check_deadline() -> int:
        nonlocal expired
        expired = monotonic() >= deadline
        return int(expired)

    connection.set_progress_handler(check_deadline, 1000)
    try:
        yield
    except sqlite3.OperationalError as error:
        if expired:
            raise TimeoutError("历史取材达到 SQLite 读取期限") from error
        raise
    finally:
        connection.set_progress_handler(None, 0)


def history_compaction_scope(
    connection: sqlite3.Connection, *, view_id: str, item_upper: int, visible_upper: int,
    checkpoint_ns: str, limit: int,
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    # 本地压缩保留历史展示成员。仅 Fork 可能携带可见摘要但缺少其原件。
    if connection.execute("SELECT 1 FROM fork_origins LIMIT 1").fetchone() is None:
        return (), (), False
    # 摘要的生成时间不限制其原件的时间范围，缺失的原件没有可用的时间戳。
    candidates = connection.execute(
        """
        WITH recent_summaries AS MATERIALIZED (
            SELECT item_id,item_sequence FROM item_catalog INDEXED BY item_catalog_semantic_index
            WHERE semantic_kind='compaction_summary' AND item_sequence<=:item_upper
            ORDER BY item_sequence DESC LIMIT :sample
        )
        SELECT summary.item_id,
               EXISTS (
                   SELECT 1 FROM context_membership_items member INDEXED BY membership_items_identity
                   CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id
                   WHERE member.item_sequence=summary.item_sequence AND refs.view_id=:view
                     AND member.visible=1 AND member.logical_item_ordinal<=:visible_upper
               )
        FROM recent_summaries summary
        """,
        {"item_upper": item_upper, "visible_upper": visible_upper, "view": view_id, "sample": limit + 1},
    ).fetchall()
    summaries = tuple(item_id for item_id, visible in candidates[:limit] if visible)
    if not summaries:
        return (), (), len(candidates) > limit
    gaps = connection.execute(
        """
        WITH RECURSIVE origins(summary_id,item_id,session_id,thread_id) AS (
            SELECT value,value,NULL,NULL FROM json_each(:summaries)
            UNION
            SELECT origins.summary_id,relation.target_id,relation.target_session_id,relation.target_thread_id
            FROM origins CROSS JOIN item_catalog summary USING(item_id)
            CROSS JOIN canonical_item_relation_targets relation USING(item_sequence)
            WHERE summary.semantic_kind='compaction_summary' AND relation.relation='derived_from'
              AND relation.target_kind='canonical_item'
        )
        SELECT DISTINCT origins.summary_id
        FROM origins CROSS JOIN compaction_history_range_index history ON history.detached_item_id=origins.item_id
        WHERE history.checkpoint_ns=:namespace AND history.item_sequence IS NULL
          AND history.source_session_id=origins.session_id AND history.source_thread_id=origins.thread_id
          AND NOT EXISTS (
              SELECT 1 FROM item_catalog source WHERE source.item_id=history.detached_item_id
                AND source.source_revision=history.detached_revision AND source.item_sequence<=:item_upper
          )
        """,
        {"summaries": json.dumps(summaries), "namespace": checkpoint_ns, "item_upper": item_upper},
    ).fetchall()
    return summaries, tuple(row[0] for row in gaps), len(candidates) > limit


def history_time_candidates(
    connection: sqlite3.Connection, *, view_id: str, item_upper: int, commit_upper: int, visible_upper: int,
    start: int, end: int, position: tuple[int, int], reverse: bool, limit: int, include_tool_results: bool,
    checkpoint_ns: str, summary_ids: tuple[str, ...],
) -> list[tuple[int, int, str, int, bool]]:
    order, seek = ("DESC", "<") if reverse else ("ASC", ">")
    connection.create_function("history_provider_tool_id", 2, lambda model, call:
        provider_tool_call_id(ItemProjectionIdentity(model_call_id=model), call), deterministic=True)
    # SQLite 只能在分开查询时对同一时刻中的 item_sequence 真正 seek。
    return connection.execute(
        f"""
        WITH same_time AS MATERIALIZED (
            SELECT created_at_utc_us AS time_us, item_sequence, item_id, jsonl_length, semantic_kind, wire_role
            FROM item_catalog INDEXED BY item_catalog_created_at_seek
            WHERE created_at_utc_us=:time AND item_sequence{seek}:sequence AND :time<:end
              AND item_sequence<=:item_upper
            ORDER BY item_sequence {order} LIMIT :limit
        ), other_times AS MATERIALIZED (
            SELECT created_at_utc_us AS time_us, item_sequence, item_id, jsonl_length, semantic_kind, wire_role
            FROM item_catalog INDEXED BY item_catalog_created_at_seek
            WHERE created_at_utc_us{seek}:time AND created_at_utc_us>=:start AND created_at_utc_us<:end
              AND item_sequence<=:item_upper
            ORDER BY created_at_utc_us {order}, item_sequence {order}
            LIMIT (:limit-(SELECT count(*) FROM same_time))
        ),
        candidates AS MATERIALIZED (
            SELECT * FROM same_time UNION ALL SELECT * FROM other_times
        ), visible AS MATERIALIZED (
            SELECT candidate.*, i.message_group_id, i.turn_id, i.execution_id, i.tool_call_id,
                   i.projection_manifest_json AS projection,
                   json_extract(i.projection_manifest_json,'$.projection_identity') AS identity
            FROM candidates candidate JOIN item_catalog i USING(item_id)
            -- 派生模型输出可查询，但没有对话 Turn，不能回流到取材输入。
            WHERE i.turn_id IS NOT NULL
              AND COALESCE(json_extract(i.projection_manifest_json,'$.source_manifest.protection'),'public')='public'
              AND (
                (candidate.semantic_kind,candidate.wire_role) IN (('user_input','user'),('assistant_output','assistant'))
                OR (:include_tool_results AND (candidate.semantic_kind,candidate.wire_role)=('tool_result','tool'))
            ) AND (EXISTS (
                SELECT 1 FROM context_membership_items member INDEXED BY membership_items_identity
                CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id
                WHERE member.item_sequence=candidate.item_sequence AND refs.view_id=:view
                  AND member.visible=1 AND member.logical_item_ordinal<=:visible_upper
            ) OR EXISTS (
                SELECT 1 FROM compaction_history_range_index history
                CROSS JOIN json_each(:summaries) roots
                CROSS JOIN item_catalog summary ON summary.item_id=roots.value
                CROSS JOIN canonical_item_relation_targets relation ON relation.item_sequence=summary.item_sequence
                WHERE history.item_sequence=i.item_sequence AND history.checkpoint_ns=:namespace
                  AND relation.relation='derived_from' AND relation.target_kind='canonical_item'
                  AND relation.target_id=i.item_id
                  AND relation.target_session_id=history.source_session_id
                  AND relation.target_thread_id=history.source_thread_id
            )) AND (candidate.semantic_kind<>'user_input' OR NOT EXISTS (
                -- 旧执行引导可单独显示回执，只有切点前已封存采用的条目才是对话证据。
                SELECT 1 FROM execution_steers legacy WHERE legacy.item_id=candidate.item_id
                  AND NOT EXISTS (
                      SELECT 1 FROM storage_commits seal
                      WHERE seal.commit_kind='assembly_sealed' AND seal.subject_id=legacy.assembly_id
                        AND seal.idempotency_key='assembly:' || legacy.assembly_id
                        AND seal.status='committed' AND seal.commit_id<=:commit_upper
                  )
            ))
        ), covered_tools AS MATERIALIZED (
            -- 一个调用只交付最早仍可读的结果载体。按模型调用定位，
            -- 不受本页的时间范围、续点或另一轮复用的 Provider ID 影响。
            SELECT result.item_id FROM visible result
            WHERE result.semantic_kind='tool_result' AND result.tool_call_id IS NOT NULL
              AND json_extract(result.identity,'$.model_call_id') IS NOT NULL
              AND EXISTS (
                SELECT 1 FROM item_catalog prior INDEXED BY item_catalog_model_tool_index
                WHERE json_extract(prior.projection_manifest_json,'$.projection_identity.model_call_id')
                        =json_extract(result.identity,'$.model_call_id')
                  AND prior.semantic_kind='tool_result' AND prior.wire_role='tool'
                  AND prior.turn_id IS result.turn_id AND prior.execution_id IS result.execution_id
                  AND prior.item_sequence<result.item_sequence
                  AND prior.tool_call_id IN (
                      history_provider_tool_id(json_extract(result.identity,'$.model_call_id'),result.tool_call_id),
                      json_extract(result.identity,'$.model_call_id') || ':tool-call:' ||
                        history_provider_tool_id(json_extract(result.identity,'$.model_call_id'),result.tool_call_id)
                  )
                  AND COALESCE(json_extract(prior.projection_manifest_json,'$.source_manifest.protection'),'public')='public'
                  AND EXISTS (
                      SELECT 1 FROM context_membership_items member INDEXED BY membership_items_identity
                      CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id
                      WHERE member.item_sequence=prior.item_sequence AND refs.view_id=:view
                        AND member.visible=1 AND member.logical_item_ordinal<=:visible_upper
                  )
              )
        ), covered_parts AS MATERIALIZED (
            -- checkpoint 同步晚于流式原件。按明确的 part 引用保留原件时间；
            -- 只有原件在冻结范围可读时才移除对应的 checkpoint 镜像。
            SELECT part.item_id FROM visible part
            WHERE part.semantic_kind='assistant_output' AND json_extract(part.identity,'$.block_id') IS NULL
              AND EXISTS (
                SELECT 1 FROM item_catalog anchor INDEXED BY item_catalog_model_tool_index
                CROSS JOIN json_each(anchor.projection_manifest_json,'$.projection_identity.content_part_refs') ref
                WHERE json_extract(anchor.projection_manifest_json,'$.projection_identity.model_call_id')
                         =json_extract(part.identity,'$.model_call_id')
                  AND (anchor.item_id=part.item_id OR (anchor.message_group_id=part.message_group_id
                       AND anchor.turn_id IS part.turn_id AND anchor.execution_id IS part.execution_id))
                  AND anchor.item_sequence<=:item_upper
                  AND ref.key=COALESCE(json_extract(part.projection,'$.projection_group.ordinal'),0)
                  AND json_extract(ref.value,'$.type')='text'
                  AND EXISTS (
                      SELECT 1 FROM item_catalog stream INDEXED BY item_catalog_model_tool_index
                      WHERE json_extract(stream.projection_manifest_json,'$.projection_identity.model_call_id')
                               =json_extract(part.identity,'$.model_call_id')
                        AND stream.semantic_kind='assistant_output' AND stream.wire_role='assistant'
                        AND stream.item_sequence<=:item_upper AND stream.turn_id IS part.turn_id
                        AND COALESCE(json_extract(stream.projection_manifest_json,'$.source_manifest.protection'),'public')='public'
                        AND json_extract(stream.projection_manifest_json,'$.projection_identity.block_id')
                               =json_extract(part.identity,'$.model_call_id') || ':block:' || json_extract(ref.value,'$.id')
                        AND EXISTS (
                            SELECT 1 FROM context_membership_items member INDEXED BY membership_items_identity
                            CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id
                            WHERE member.item_sequence=stream.item_sequence AND refs.view_id=:view
                              AND member.visible=1 AND member.logical_item_ordinal<=:visible_upper
                        )
                  )
              )
        )
        SELECT candidate.time_us, candidate.item_sequence, candidate.item_id, candidate.jsonl_length,
               visible.item_id IS NOT NULL AND covered_parts.item_id IS NULL AND covered_tools.item_id IS NULL
        FROM candidates candidate LEFT JOIN visible USING(item_id) LEFT JOIN covered_parts USING(item_id)
                                  LEFT JOIN covered_tools USING(item_id)
        ORDER BY candidate.time_us {order}, candidate.item_sequence {order}
        """,
        {"start": start, "end": end, "time": position[0], "sequence": position[1], "limit": limit,
         "item_upper": item_upper, "commit_upper": commit_upper, "view": view_id, "visible_upper": visible_upper,
         "namespace": checkpoint_ns, "summaries": json.dumps(summary_ids), "include_tool_results": include_tool_results},
    ).fetchall()
