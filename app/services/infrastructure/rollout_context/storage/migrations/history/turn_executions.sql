SELECT tr.turn_id, tr.status, tr.final_item_id, tr.session_id,
       tr.thread_id, tr.last_execution_id, e.execution_id, e.session_id,
       e.thread_id, e.turn_id, e.job_id, tr.created_at, tr.updated_at, tr.root_input_item_id,
       (SELECT MIN(started_at) FROM executions attempt
        WHERE attempt.session_id=tr.session_id AND attempt.thread_id=tr.thread_id AND attempt.turn_id=tr.turn_id),
       acceptance.task_trigger,
       -- 用量只属于原消息组的锚点，独立于活动页裁剪与正文加载。
       (SELECT json_object(
                   'model', json_extract(item.projection_manifest_json, '$.extensions."boxteam.model-source".value.model'),
                   'usage', json_extract(item.projection_manifest_json, '$.extensions."boxteam.checkpoint.annotations".value.token_usage')
               )
        FROM item_catalog item
        JOIN storage_commits commit_record ON commit_record.commit_id=item.commit_id AND commit_record.status='committed'
        JOIN context_view_items member ON member.item_id=item.item_id AND member.view_id=?
            AND member.visible=1 AND member.source_kind='canonical'
        WHERE item.execution_id=e.execution_id AND item.turn_id=tr.turn_id
          AND item.status='completed' AND item.wire_role='assistant'
          AND json_extract(item.projection_manifest_json, '$.projection_identity.model_call_id')=e.last_model_call_id
          AND json_type(item.projection_manifest_json, '$.projection_identity.projection_message_id')='text'
        ORDER BY item.item_sequence DESC LIMIT 1) AS last_model_request
FROM turn_records tr
JOIN turn_acceptances acceptance ON acceptance.session_id=tr.session_id
    AND acceptance.thread_id=tr.thread_id AND acceptance.turn_id=tr.turn_id
LEFT JOIN executions e ON e.execution_id=tr.last_execution_id
WHERE tr.turn_id IN ({turn_ids})
