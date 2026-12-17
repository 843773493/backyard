ALTER TABLE execution_queue ADD COLUMN human_text_admitted INTEGER
    CHECK(human_text_admitted IS NULL OR human_text_admitted=1);

-- 仅回填在原线程已真正开始、且满足现行根输入合同的 Job，不重新受理或改绑。
UPDATE execution_queue
SET human_text_admitted=1
WHERE job_id IS NOT NULL AND execution_id IN (
    SELECT execution.execution_id
    FROM executions execution
    JOIN turn_records turn ON turn.initial_execution_id=execution.execution_id
    JOIN item_projections projection ON projection.item_id=turn.root_input_item_id
    WHERE execution.started_at IS NOT NULL AND turn.accepted_ingress_id IS NOT NULL
        AND projection.semantic_kind='user_input' AND projection.content_length>0
);

-- 两层均只恢复派生的最早序号，不复制正文或修改 view 成员。
INSERT INTO context_block_text_bounds
SELECT block_id, facet, MIN(logical_item_ordinal) FROM context_text_members
GROUP BY block_id, facet;

INSERT INTO context_view_text_bounds
SELECT refs.view_id, refs.block_ordinal, bounds.facet, bounds.first_ordinal
FROM context_view_item_blocks refs JOIN context_block_text_bounds bounds USING(block_id);
