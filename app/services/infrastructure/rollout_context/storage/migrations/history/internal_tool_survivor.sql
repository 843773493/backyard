-- 同一调用的流式与请求载体保留最早的可见成员，查找范围不受分页锚点影响。
(item.semantic_kind NOT IN ('tool_call', 'tool_result') OR NOT EXISTS (
    SELECT 1
    FROM (SELECT json_extract(item.projection_manifest_json, '$.projection_identity.model_call_id') AS model_call_id) AS scope
    CROSS JOIN item_catalog AS earlier INDEXED BY item_catalog_model_tool_index
    CROSS JOIN context_membership_items AS member INDEXED BY membership_items_identity ON member.item_sequence=earlier.item_sequence
    CROSS JOIN context_block_page_entries AS refs ON refs.block_id=member.block_id
    WHERE scope.model_call_id IS NOT NULL
        AND json_extract(earlier.projection_manifest_json, '$.projection_identity.model_call_id')=scope.model_call_id
        AND earlier.execution_id=item.execution_id AND earlier.turn_id IS NULL
        AND earlier.semantic_kind=item.semantic_kind
        AND earlier.tool_call_id IN (
            item.tool_call_id,
            CASE WHEN substr(item.tool_call_id,1,length(scope.model_call_id)+11)=scope.model_call_id||':tool-call:'
                THEN substr(item.tool_call_id,length(scope.model_call_id)+12)
                ELSE scope.model_call_id||':tool-call:'||item.tool_call_id END
        )
        AND {page_check}
        AND member.visible=1 AND member.source_kind='display_only'
        AND member.logical_item_ordinal<membership.logical_item_ordinal
))
