SELECT tr.turn_id, tr.status, tr.final_item_id, tr.session_id,
       tr.thread_id, tr.last_execution_id, e.execution_id, e.session_id,
       e.thread_id, e.turn_id, e.job_id, tr.created_at, tr.updated_at, tr.root_input_item_id,
       (SELECT MIN(started_at) FROM executions attempt
        WHERE attempt.session_id=tr.session_id AND attempt.thread_id=tr.thread_id AND attempt.turn_id=tr.turn_id),
       acceptance.task_trigger,
       -- 首末按 Turn 的真实执行顺序取指针。用量随已提交消息组保留，独立于正文分页。
       (SELECT json_group_object(boundary.kind, json_object(
                   'model_call_id', call.model_call_id,
                   'model', COALESCE(anchor.model, call.provider),
                   'outcome', call.outcome,
                   'session_id', call.session_id,
                   'thread_id', call.thread_id,
                   'usage', json(anchor.usage)
               ))
        FROM (
            SELECT 'first_model_request' AS kind, (
                SELECT execution.first_model_call_id
                FROM turn_execution_links link JOIN executions execution USING (execution_id)
                WHERE link.session_id=tr.session_id AND link.thread_id=tr.thread_id AND link.turn_id=tr.turn_id
                  AND execution.first_model_call_id IS NOT NULL
                ORDER BY link.execution_ordinal LIMIT 1
            ) AS call_id
            UNION ALL
            SELECT 'last_model_request', COALESCE(e.last_model_call_id, (
                SELECT execution.last_model_call_id
                FROM turn_execution_links link JOIN executions execution USING (execution_id)
                WHERE link.session_id=tr.session_id AND link.thread_id=tr.thread_id AND link.turn_id=tr.turn_id
                  AND execution.last_model_call_id IS NOT NULL
                ORDER BY link.execution_ordinal DESC LIMIT 1
            ))
        ) boundary
        JOIN model_calls call ON call.model_call_id=boundary.call_id
          AND call.session_id=tr.session_id AND call.thread_id=tr.thread_id
        LEFT JOIN (
            SELECT item.item_id,
                   json_extract(item.projection_manifest_json, '$.extensions."boxteam.model-source".value.model') AS model,
                   json_extract(item.projection_manifest_json, '$.extensions."boxteam.checkpoint.annotations".value.token_usage') AS usage
            FROM item_catalog item
        ) anchor ON anchor.item_id=(
            SELECT item.item_id
            FROM item_catalog item INDEXED BY item_catalog_model_tool_index
            JOIN storage_commits commit_record ON commit_record.commit_id=item.commit_id AND commit_record.status='committed'
            JOIN context_view_items member ON member.item_id=item.item_id AND member.view_id=?
                AND member.visible=1 AND member.source_kind='canonical'
            WHERE item.execution_id=call.execution_id AND item.turn_id=tr.turn_id
              AND item.status='completed' AND item.wire_role='assistant'
              -- 去掉右侧列的 TEXT affinity，使 SQLite 按 JSON 表达式索引点查。
              AND json_extract(item.projection_manifest_json, '$.projection_identity.model_call_id')=+call.model_call_id
              AND json_type(item.projection_manifest_json, '$.projection_identity.projection_message_id')='text'
            ORDER BY item.item_sequence DESC LIMIT 1
        )) AS model_requests,
       composer.composer_operation_id
FROM turn_records tr
JOIN turn_acceptances acceptance ON acceptance.session_id=tr.session_id
    AND acceptance.thread_id=tr.thread_id AND acceptance.turn_id=tr.turn_id
LEFT JOIN executions e ON e.execution_id=tr.last_execution_id
LEFT JOIN execution_queue composer ON composer.checkpoint_ns=''
    AND composer.execution_id=tr.initial_execution_id
WHERE tr.turn_id IN ({turn_ids})
