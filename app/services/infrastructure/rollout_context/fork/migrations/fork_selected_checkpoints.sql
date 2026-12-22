CREATE TEMP TABLE fork_selected_checkpoints AS
WITH RECURSIVE lineage(view_id) AS (
    SELECT ?
    UNION
    SELECT view.parent_view_id FROM lineage CROSS JOIN context_views view USING(view_id)
    WHERE view.parent_view_id IS NOT NULL
    UNION
    -- Fork 的新 head 是独立运行根，但仍可能保有原来的精确历史 checkpoint。
    SELECT original.view_id FROM lineage CROSS JOIN checkpoints head USING(view_id)
    JOIN checkpoints original
      ON original.checkpoint_id=json_extract(head.metadata_json,'$.fork_context_checkpoint_id')
     AND original.checkpoint_ns=head.checkpoint_ns
    WHERE json_extract(head.metadata_json,'$.source')='fork'
), candidates AS MATERIALIZED (
    SELECT cp.checkpoint_id, cp.view_id
    FROM lineage CROSS JOIN checkpoints cp USING(view_id)
    WHERE cp.commit_id <= ? AND cp.checkpoint_ns=?
      AND (json_type(cp.metadata_json,'$.backyard_execution_binding') IS NULL
       OR json_extract(cp.metadata_json,'$.backyard_execution_binding.execution_id')
          IN (SELECT execution_id FROM fork_selected_executions))
), views AS MATERIALIZED (
    SELECT view_id FROM candidates
    UNION
    SELECT channel.context_view_id
    FROM candidates cp CROSS JOIN checkpoint_channels channel USING(checkpoint_id)
    WHERE channel.context_view_id IS NOT NULL
), incompatible AS MATERIALIZED (
    SELECT views.view_id FROM views WHERE EXISTS (
        SELECT 1 FROM context_view_item_blocks refs CROSS JOIN context_membership_item_ids member USING(block_id)
        WHERE refs.view_id=views.view_id AND NOT EXISTS (
            SELECT 1 FROM fork_selected_items selected WHERE selected.item_id=member.item_id)
    )
)
SELECT cp.checkpoint_id FROM candidates cp
WHERE cp.view_id NOT IN (SELECT view_id FROM incompatible)
  AND NOT EXISTS (
    SELECT 1 FROM checkpoint_channels channel
    WHERE channel.checkpoint_id=cp.checkpoint_id
      AND channel.context_view_id IN (SELECT view_id FROM incompatible)
)
