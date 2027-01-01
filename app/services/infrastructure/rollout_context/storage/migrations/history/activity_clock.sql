-- 结果先于同一请求的后续声明或完整消息提交，才有生成与执行重叠的证据。
-- 只沿本次执行、同一请求累计已覆盖时间，原始创建时间仍由 Item 提供。
, concurrent_requests AS (
    SELECT execution_id,part_scope FROM clock_members
    WHERE part_scope IS NOT NULL AND execution_id IS NOT NULL
    GROUP BY execution_id,part_scope
    HAVING MIN(stored_ordinal) FILTER (WHERE kind='tool_result')
        < MAX(stored_ordinal) FILTER (WHERE kind IN ('tool_call','reasoning','reasoning_summary','text','assistant_output'))
        AND MIN(logical_item_ordinal) FILTER (WHERE kind='tool_call')
        < MIN(logical_item_ordinal) FILTER (WHERE kind='tool_result')
), activity_clock AS (
    SELECT member.item_id,MAX(item.created_at_utc_us) OVER (
        PARTITION BY member.execution_id,member.part_scope ORDER BY member.logical_item_ordinal
        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
    ) AS covered_at
    FROM clock_members member JOIN concurrent_requests USING(execution_id,part_scope)
    JOIN item_catalog item ON item.item_id=member.item_id
)
