, logical_rows AS (
    -- 声明决定所属组。缺少可见声明时，保留孤立结果，不借用同名的其他请求。
    SELECT turn_id,COALESCE(MAX(group_item) FILTER (WHERE kind='tool_call'),MAX(group_item)) AS group_item,
        MAX(kind IN ('tool_call','tool_result')) AS tools,
        SUM(kind IN ('reasoning','reasoning_summary')) AS thoughts,
        MAX(CASE WHEN subcall_states IS NOT NULL THEN
            (SELECT COALESCE(SUM(value),0) FROM json_each(subcall_states)) ELSE 0 END) AS subcalls
    FROM coordinates WHERE counted AND survives AND representative=1
        AND kind IN ('tool_call','tool_result','reasoning','reasoning_summary')
    GROUP BY turn_id,execution_id,part_scope,kind IN ('tool_call','tool_result'),member_key
), group_stats AS MATERIALIZED (
    SELECT turn_id,group_item,SUM(tools) AS tools,SUM(thoughts) AS thoughts,SUM(subcalls) AS subcalls
    FROM logical_rows GROUP BY turn_id,group_item
)
