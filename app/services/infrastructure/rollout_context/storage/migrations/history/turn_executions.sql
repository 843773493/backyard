WITH page_turns AS MATERIALIZED (
    SELECT tr.*, (:context_cutoff IS NOT NULL OR (tr.session_id,tr.thread_id)<>(:session_id,:thread_id)) AS imported,
        CASE WHEN :context_cutoff IS NULL THEN tr.last_execution_id ELSE COALESCE((
            SELECT link.execution_id FROM turn_execution_links link
            WHERE link.turn_id=tr.turn_id AND link.session_id=tr.session_id AND link.thread_id=tr.thread_id
                AND EXISTS (
                    SELECT 1 FROM item_catalog item CROSS JOIN context_view_items member
                    WHERE item.turn_id=tr.turn_id AND item.execution_id=link.execution_id
                        AND item.commit_id<=:commit_cutoff
                        AND member.item_id=item.item_id AND member.view_id=:view_id AND member.visible=1
                        AND member.context_selected=1 AND member.context_ordinal<=:context_cutoff
                )
            ORDER BY link.execution_ordinal DESC LIMIT 1
        ), tr.initial_execution_id) END AS selected_execution_id
    FROM json_each(:turn_ids) requested CROSS JOIN turn_records tr ON tr.turn_id=requested.value
), imported_calls AS MATERIALIZED (
    -- 制品可以保留截点外的审计依赖。只有冻结视图实际选中的输出证明请求属于这段历史。
    SELECT tr.turn_id, call.model_call_id, link.execution_ordinal, call.attempt
    FROM page_turns tr
    CROSS JOIN item_catalog item ON item.turn_id=tr.turn_id
    CROSS JOIN context_view_items member ON member.item_id=item.item_id AND member.view_id=:view_id
        AND member.visible=1 AND member.context_selected=1 AND member.source_kind='canonical'
        AND (:context_cutoff IS NULL OR member.context_ordinal<=:context_cutoff)
    JOIN storage_commits commit_record ON commit_record.commit_id=item.commit_id AND commit_record.status='committed'
        AND (:commit_cutoff IS NULL OR commit_record.commit_id<=:commit_cutoff)
    JOIN model_calls call ON call.model_call_id=json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id')
        AND call.session_id=tr.session_id AND call.thread_id=tr.thread_id AND call.execution_id=item.execution_id
    JOIN turn_execution_links link ON link.execution_id=call.execution_id
        AND link.session_id=tr.session_id AND link.thread_id=tr.thread_id AND link.turn_id=tr.turn_id
    WHERE tr.imported AND (tr.status<>'completed_empty' OR :context_cutoff IS NOT NULL)
        AND item.status='completed' AND item.wire_role='assistant'
    UNION
    -- 没有输出时沿捕获时选中的原 checkpoint 保留封存请求。
    SELECT tr.turn_id, call.model_call_id, link.execution_ordinal, call.attempt
    FROM checkpoints cp
    JOIN checkpoint_context_source_snapshots source ON source.checkpoint_id=cp.checkpoint_id
    JOIN context_assemblies assembly ON assembly.assembly_id=source.source_assembly_id
        AND assembly.session_id=source.session_id AND assembly.thread_id=source.thread_id
    JOIN model_calls call ON call.model_call_id=assembly.model_call_id
        AND call.session_id=assembly.session_id AND call.thread_id=assembly.thread_id
        AND call.execution_id=assembly.execution_id AND call.assembly_id=assembly.assembly_id
    JOIN turn_execution_links link ON link.execution_id=call.execution_id
        AND link.session_id=call.session_id AND link.thread_id=call.thread_id
    JOIN page_turns tr ON tr.turn_id=link.turn_id AND tr.selected_execution_id=link.execution_id
        AND tr.session_id=link.session_id AND tr.thread_id=link.thread_id
    WHERE cp.checkpoint_id=:checkpoint_id AND cp.commit_id<=:commit_cutoff
        AND tr.status='completed_empty'
)
SELECT tr.turn_id, tr.status, tr.final_item_id, tr.session_id,
       tr.thread_id, tr.selected_execution_id, e.execution_id, e.session_id,
       e.thread_id, e.turn_id, e.job_id, tr.created_at, tr.updated_at, tr.root_input_item_id,
       (SELECT MIN(started_at) FROM executions attempt
        WHERE attempt.session_id=tr.session_id AND attempt.thread_id=tr.thread_id AND attempt.turn_id=tr.turn_id
          AND (:context_cutoff IS NULL OR attempt.execution_id=tr.selected_execution_id)),
       acceptance.task_trigger, acceptance.turn_id,
       -- 首末按 Turn 的真实执行顺序取指针。用量随已提交消息组保留，独立于正文分页。
       CASE WHEN NOT :input_preview THEN (SELECT json_group_object(boundary.kind, json_object(
                   'model_call_id', call.model_call_id,
                   'model', COALESCE(anchor.model, call.provider),
                   'outcome', CASE WHEN :context_cutoff IS NULL THEN call.outcome END,
                   'session_id', call.session_id,
                   'thread_id', call.thread_id,
                   'usage', json(anchor.usage)
               ))
        FROM (
            SELECT 'first_model_request' AS kind,
                CASE WHEN tr.imported AND (tr.status<>'completed_empty' OR :context_cutoff IS NOT NULL) THEN (
                SELECT model_call_id FROM imported_calls WHERE turn_id=tr.turn_id
                ORDER BY execution_ordinal, attempt LIMIT 1
            ) ELSE (
                SELECT execution.first_model_call_id
                FROM turn_execution_links link JOIN executions execution USING (execution_id)
                WHERE link.session_id=tr.session_id AND link.thread_id=tr.thread_id AND link.turn_id=tr.turn_id
                  AND execution.first_model_call_id IS NOT NULL
                ORDER BY link.execution_ordinal LIMIT 1
            ) END AS call_id
            UNION ALL
            SELECT 'last_model_request',
                CASE WHEN tr.imported AND (tr.status<>'completed_empty' OR :context_cutoff IS NOT NULL) THEN (
                SELECT model_call_id FROM imported_calls WHERE turn_id=tr.turn_id
                ORDER BY execution_ordinal DESC, attempt DESC LIMIT 1
            ) ELSE COALESCE(e.last_model_call_id, (
                SELECT execution.last_model_call_id
                FROM turn_execution_links link JOIN executions execution USING (execution_id)
                WHERE link.session_id=tr.session_id AND link.thread_id=tr.thread_id AND link.turn_id=tr.turn_id
                  AND execution.last_model_call_id IS NOT NULL
                ORDER BY link.execution_ordinal DESC LIMIT 1
            )) END
        ) boundary
        JOIN model_calls call ON call.model_call_id=boundary.call_id
          AND call.session_id=tr.session_id AND call.thread_id=tr.thread_id
        LEFT JOIN (
            SELECT item.item_id,
                   json_extract(item.projection_manifest_json, '$.extensions."backyard.model-source".value.model') AS model,
                   json_extract(item.projection_manifest_json, '$.extensions."backyard.checkpoint.annotations".value.token_usage') AS usage
            FROM item_catalog item
        ) anchor ON anchor.item_id=(
            SELECT item.item_id
            FROM item_catalog item INDEXED BY item_catalog_model_tool_index
            JOIN storage_commits commit_record ON commit_record.commit_id=item.commit_id AND commit_record.status='committed'
            JOIN context_view_items member ON member.item_id=item.item_id AND member.view_id=:view_id
                AND member.visible=1 AND member.source_kind='canonical'
                AND (NOT tr.imported OR member.context_selected=1)
                AND (:context_cutoff IS NULL OR member.context_ordinal<=:context_cutoff)
            WHERE item.execution_id=call.execution_id AND item.turn_id=tr.turn_id
              AND (:commit_cutoff IS NULL OR item.commit_id<=:commit_cutoff)
              AND item.status='completed' AND item.wire_role='assistant'
              -- 去掉右侧列的 TEXT affinity，使 SQLite 按 JSON 表达式索引点查。
              AND json_extract(item.projection_manifest_json, '$.projection_identity.model_call_id')=+call.model_call_id
              AND json_type(item.projection_manifest_json, '$.projection_identity.projection_message_id')='text'
            ORDER BY item.item_sequence DESC LIMIT 1
        )) END AS model_requests,
       composer.composer_operation_id,
       CASE WHEN :context_cutoff IS NOT NULL THEN (
           SELECT MAX(item.created_at) FROM item_catalog item
           CROSS JOIN context_view_items member ON member.item_id=item.item_id AND member.view_id=:view_id
               AND member.visible=1 AND member.context_selected=1 AND member.context_ordinal<=:context_cutoff
           WHERE item.turn_id=tr.turn_id AND item.commit_id<=:commit_cutoff
       ) END AS frozen_updated_at
FROM page_turns tr
LEFT JOIN turn_acceptances acceptance ON acceptance.session_id=tr.session_id
    AND acceptance.thread_id=tr.thread_id AND acceptance.turn_id=tr.turn_id
LEFT JOIN executions e ON e.execution_id=tr.selected_execution_id
LEFT JOIN execution_queue composer ON composer.checkpoint_ns=''
    AND composer.execution_id=tr.initial_execution_id
