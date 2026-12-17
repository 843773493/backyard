-- 使用原件仍留存时的本地 Item 坐标，或精确查找先前 Fork 留下的来源记录。
WITH origins AS MATERIALIZED (
    SELECT DISTINCT relation.target_id AS item_id,
        relation.target_session_id AS session_id,relation.target_thread_id AS thread_id
    FROM frozen.item_catalog summary CROSS JOIN frozen.canonical_item_relation_targets relation USING(item_sequence)
    WHERE summary.semantic_kind='compaction_summary' AND relation.relation='derived_from'
        AND relation.target_kind='canonical_item'
), namespace(name) AS (VALUES (?)), selected AS MATERIALIZED (
    SELECT range.checkpoint_ns,range.line_start FROM namespace CROSS JOIN origins
    CROSS JOIN main.item_catalog item USING(item_id)
    CROSS JOIN main.compaction_history_range_index range USING(item_sequence)
    WHERE range.checkpoint_ns=namespace.name AND range.source_session_id=origins.session_id
        AND range.source_thread_id=origins.thread_id
    UNION
    SELECT range.checkpoint_ns,range.line_start FROM namespace CROSS JOIN origins
    CROSS JOIN main.compaction_history_range_index range ON range.detached_item_id=origins.item_id
    WHERE range.checkpoint_ns=namespace.name AND range.item_sequence IS NULL
        AND range.source_session_id=origins.session_id AND range.source_thread_id=origins.thread_id
)
INSERT INTO frozen.compaction_history_range_index(
    checkpoint_ns,line_start,line_count,adopted_control_sequence,item_sequence,source_session_id,source_thread_id,
    detached_item_id,detached_revision,detached_hash
)
SELECT range.checkpoint_ns,range.line_start,range.line_count,range.adopted_control_sequence,
    item.item_sequence,range.source_session_id,range.source_thread_id,
    CASE WHEN item.item_sequence IS NULL THEN range.item_id END,
    CASE WHEN item.item_sequence IS NULL THEN range.source_revision END,
    CASE WHEN item.item_sequence IS NULL THEN range.content_hash END
FROM selected CROSS JOIN main.compaction_history_ranges range USING(checkpoint_ns,line_start)
LEFT JOIN frozen.item_catalog item USING(item_id,source_revision,content_hash);
