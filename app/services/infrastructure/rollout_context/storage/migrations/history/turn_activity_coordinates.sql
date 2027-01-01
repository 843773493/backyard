WITH finals AS MATERIALIZED (
    SELECT key AS turn_id,value AS final_item_id FROM json_each(:final_items)
), members AS MATERIALIZED (
    SELECT item.item_id,item.item_sequence,item.turn_id,item.semantic_kind,item.execution_id,
        item.tool_call_id,item.message_group_id,item.created_at,item.projection_manifest_json,
        membership.logical_item_ordinal,
        json_extract(item.projection_manifest_json,'$.projection_identity') AS identity,
        record.final_item_id,
        CASE WHEN selected.final_message_sequence IS NOT NULL
            AND json_extract(final.projection_manifest_json,'$.projection_group') IS NOT NULL
            THEN final.message_group_id END AS final_message_group_id
    FROM item_catalog item
    CROSS JOIN context_membership_items membership INDEXED BY membership_items_identity
        ON membership.item_sequence=item.item_sequence AND membership.visible=1 AND membership.source_kind='canonical'
        AND (:context_cutoff IS NULL OR membership.context_selected=1 AND membership.context_ordinal<=:context_cutoff)
    CROSS JOIN context_block_page_entries refs ON refs.block_id=membership.block_id AND {page_check}
    LEFT JOIN finals record ON record.turn_id=item.turn_id
    JOIN context_view_turns selected ON selected.turn_id=item.turn_id AND selected.view_id=:view_id
    LEFT JOIN item_catalog final ON final.item_id=record.final_item_id
    WHERE item.turn_id IN (SELECT value FROM json_each(:turn_ids))
        AND (:commit_cutoff IS NULL OR item.commit_id<=:commit_cutoff)
        AND item.semantic_kind IN ('reasoning','tool_call','tool_result','compaction_summary','assistant_output')
), carriers AS MATERIALIZED (
    SELECT *,json_extract(identity,'$.model_call_id') AS part_scope FROM members
)
{replacements}
, final_reasoning_mirrors AS MATERIALIZED (
    -- Final 的 checkpoint 带有实际推理的副本。仅在明确引用的原件也
    -- 属于当前 view 时，保留原件的因果位置和时间。
    SELECT DISTINCT mirror.item_id AS mirror_id, stream.item_id AS stream_id
    FROM carriers AS anchor
    CROSS JOIN json_each(anchor.identity, '$.content_part_refs') AS part
    JOIN carriers AS mirror ON mirror.turn_id=anchor.turn_id
        AND mirror.part_scope=anchor.part_scope AND mirror.execution_id IS anchor.execution_id
        AND (mirror.item_id=anchor.item_id OR mirror.message_group_id=anchor.message_group_id)
        AND mirror.semantic_kind='reasoning' AND json_extract(mirror.identity,'$.block_id') IS NULL
        AND part.key=COALESCE(json_extract(mirror.projection_manifest_json,'$.projection_group.ordinal'),0)
    JOIN carriers AS stream ON stream.turn_id=mirror.turn_id
        AND stream.part_scope=mirror.part_scope AND stream.execution_id IS mirror.execution_id
        AND stream.semantic_kind='reasoning' AND stream.item_sequence<mirror.item_sequence
        AND json_extract(stream.identity,'$.block_id')=stream.part_scope||':block:'||json_extract(part.value,'$.id')
        AND json_extract(stream.identity,'$.block_index')=json_extract(part.value,'$.index')
    WHERE anchor.item_id=anchor.final_item_id
        OR anchor.message_group_id=anchor.final_message_group_id
)
, surviving_items AS MATERIALIZED (
    SELECT item.item_id,item.item_sequence,item.turn_id,item.semantic_kind,item.tool_call_id,item.execution_id,
        CASE WHEN item.semantic_kind='tool_result' THEN
            json_extract(item.projection_manifest_json,'$.tool_ui.program.states') END AS subcall_states,
        item.message_group_id,item.created_at,item.logical_item_ordinal AS stored_ordinal,item.part_scope,
        CASE WHEN item.semantic_kind='assistant_output' THEN 'text'
            WHEN item.semantic_kind='reasoning' THEN reasoning.kind
            ELSE item.semantic_kind END AS kind,
        (item.semantic_kind='assistant_output' AND (
            item.item_id IS item.final_item_id OR (
                item.final_message_group_id IS NOT NULL AND item.message_group_id IS item.final_message_group_id
            )
        )) AS is_final,
        (({survivor} OR item.item_id IN (SELECT stream_id FROM final_reasoning_mirrors))
            AND item.item_id NOT IN (SELECT mirror_id FROM final_reasoning_mirrors)) AS survives
    FROM carriers item
    LEFT JOIN reasoning_blocks reasoning ON reasoning.item_id=item.item_id
), identified AS (
    SELECT *,CASE WHEN semantic_kind IN ('tool_call','tool_result') AND part_scope IS NOT NULL AND tool_call_id IS NOT NULL THEN
            CASE WHEN substr(tool_call_id,1,length(part_scope)+11)=part_scope||':tool-call:'
                THEN substr(tool_call_id,length(part_scope)+12) ELSE tool_call_id END
            ELSE item_id END AS member_key
    FROM surviving_items
), ranked AS (
    SELECT *,MIN(stored_ordinal) OVER (
        PARTITION BY turn_id,execution_id,semantic_kind,part_scope,member_key
    ) AS first_position,ROW_NUMBER() OVER (
        PARTITION BY turn_id,execution_id,semantic_kind,part_scope,member_key
        -- 采用检查点声明时，和同组已替换的思考保持原模型消息顺序。
        -- 工具回执仍保留最早的实际执行结果。
        ORDER BY survives DESC, CASE WHEN semantic_kind='tool_call'
            THEN COALESCE(message_group_id IN (
                SELECT message_group_id FROM carriers
                WHERE semantic_kind='tool_call' AND json_extract(identity,'$.projection_message_id') IS NOT NULL
            ), 0) ELSE 0 END DESC,
            stored_ordinal
    ) AS representative
    FROM identified
    WHERE survives OR (:item_ids IS NOT NULL AND item_id IN (SELECT value FROM json_each(:item_ids)))
), paired AS (
    SELECT *,MIN(stored_ordinal) FILTER (WHERE kind='tool_result' AND representative=1)
        OVER (PARTITION BY turn_id,execution_id,part_scope,member_key) AS first_result,
        (representative=1 AND survives) AS visible_member
    FROM ranked
), ordered_members AS (
    -- 只有同一请求出现先回执后完整声明时，才重排其可见成员。补读的非代表行不占位置。
    SELECT *,MAX(kind='tool_call' AND representative=1 AND first_position<first_result
            AND first_result<stored_ordinal) OVER (PARTITION BY turn_id,execution_id,part_scope) AS overlapping,
        MIN(first_position) FILTER (WHERE visible_member) OVER (
            PARTITION BY turn_id,execution_id,part_scope,COALESCE(message_group_id,item_id)
            ORDER BY stored_ordinal ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS needed_by
    FROM paired
), slots AS (
    SELECT *,ROW_NUMBER() OVER (PARTITION BY turn_id,execution_id,part_scope,visible_member
        ORDER BY needed_by,stored_ordinal) AS position
    FROM ordered_members
), positions AS (
    SELECT *,CASE WHEN visible_member AND overlapping AND execution_id IS NOT NULL AND part_scope IS NOT NULL
        THEN NTH_VALUE(first_position,position) OVER (PARTITION BY turn_id,execution_id,part_scope,visible_member
            ORDER BY first_position ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
        ELSE stored_ordinal END AS logical_item_ordinal
    FROM slots
), clock_members AS (
    SELECT item_id,turn_id,execution_id,part_scope,kind,created_at,logical_item_ordinal,stored_ordinal
    FROM positions WHERE survives AND representative=1 AND NOT is_final AND kind!='reasoning_encrypted'
)
{activity_clock}
, boundaries AS (
    SELECT *,SUM(survives AND representative=1 AND NOT is_final
            AND kind NOT IN ('reasoning','reasoning_summary','reasoning_encrypted','tool_call','tool_result'))
        OVER (PARTITION BY turn_id ORDER BY logical_item_ordinal) AS activity_group,
        MAX(CASE WHEN survives AND representative=1 AND NOT is_final AND kind!='reasoning_encrypted'
            THEN logical_item_ordinal END)
            OVER (PARTITION BY turn_id ORDER BY logical_item_ordinal
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS previous_counted_ordinal
    FROM positions WHERE survives AND representative=1
        OR (:item_ids IS NOT NULL AND item_id IN (SELECT value FROM json_each(:item_ids)))
), coordinates AS MATERIALIZED (
    SELECT *,NOT is_final AND kind!='reasoning_encrypted'
        AND item_id NOT IN (SELECT value FROM json_each(:missing_item_ids)) AS counted,
        FIRST_VALUE(item_id) OVER (PARTITION BY turn_id,activity_group ORDER BY
        NOT survives OR representative!=1,
        kind NOT IN ('reasoning','reasoning_summary','reasoning_encrypted','tool_call','tool_result'),logical_item_ordinal) AS group_item
    FROM boundaries
)
{group_stats}
, totals AS (
    SELECT turn_id,SUM(tools) AS tools,SUM(thoughts) AS thoughts,SUM(subcalls) AS subcalls
    FROM group_stats GROUP BY turn_id
), stats AS (
    SELECT turn_id,COUNT(*) FILTER (WHERE counted) AS item_count,
        MIN(item_sequence) FILTER (WHERE counted) AS first_item_sequence,
        MAX(item_sequence) FILTER (WHERE counted) AS last_item_sequence,
        MIN(logical_item_ordinal) FILTER (WHERE :include_final OR NOT is_final) AS first_ordinal,
        MAX(logical_item_ordinal) FILTER (WHERE :include_final OR NOT is_final) AS last_ordinal
    FROM coordinates WHERE survives AND representative=1 GROUP BY turn_id
), page AS (
    SELECT item.item_id,item.kind,item.logical_item_ordinal,previous.created_at AS previous_created_at,
        item.group_item,item.turn_id,NULL AS item_count,NULL AS first_item_sequence,NULL AS last_item_sequence,item.is_final,
        NULL AS first_ordinal,NULL AS last_ordinal,item.tool_call_id,item.part_scope,clock.covered_at
    FROM coordinates item
    LEFT JOIN coordinates previous ON previous.turn_id=item.turn_id
        AND previous.logical_item_ordinal=item.previous_counted_ordinal AND previous.representative=1 AND previous.survives
    LEFT JOIN activity_clock clock ON clock.item_id=item.item_id
    WHERE (:item_ids IS NULL OR item.item_id IN (SELECT value FROM json_each(:item_ids)))
        AND (:before_item IS NULL OR item.logical_item_ordinal<:before_item)
        AND (:after_item IS NULL OR item.logical_item_ordinal>:after_item)
        AND (:include_final OR NOT item.is_final)
    ORDER BY CASE WHEN :around_item IS NOT NULL THEN ABS(item.logical_item_ordinal-COALESCE(
            (SELECT logical_item_ordinal FROM coordinates WHERE stored_ordinal=:around_item LIMIT 1), :around_item)) END,
        CASE WHEN :after_item IS NOT NULL THEN item.logical_item_ordinal END,
        item.logical_item_ordinal DESC LIMIT :item_limit
)
-- 分组计数只附在本页活动坐标上，避免二次引用完整分页查询。
SELECT page.*,tools,thoughts,subcalls FROM page LEFT JOIN group_stats USING(turn_id,group_item)
UNION ALL
SELECT NULL,NULL,NULL,NULL,NULL,turn_id,item_count,first_item_sequence,last_item_sequence,0,first_ordinal,last_ordinal,
    NULL,NULL,NULL,COALESCE(tools,0),COALESCE(thoughts,0),COALESCE(subcalls,0)
FROM stats LEFT JOIN totals USING(turn_id)
