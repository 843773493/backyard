WITH input(view_id,upper_bound) AS (VALUES ({view_id},{cutoff})),
selection AS MATERIALIZED (
    SELECT input.*,sets.set_sequence,sets.directory_id,sets.prefix_end
    FROM input CROSS JOIN context_views view USING(view_id)
    CROSS JOIN context_block_sets sets ON sets.set_sequence=view.block_set_sequence
),
pages AS (
    SELECT selection.view_id,selection.upper_bound,ref.page_id
    FROM selection CROSS JOIN context_block_page_refs ref INDEXED BY block_directory_context_cutoff
    WHERE ref.directory_id=selection.directory_id AND ref.page_ordinal<selection.prefix_end
      AND ref.first_context_ordinal<=selection.upper_bound
    UNION ALL
    SELECT selection.view_id,selection.upper_bound,ref.page_id
    FROM selection CROSS JOIN context_block_page_refs ref
    WHERE ref.owner_set=selection.set_sequence AND ref.first_context_ordinal<=selection.upper_bound
)
SELECT pages.view_id,entry.block_ordinal,entry.block_id,pages.upper_bound
FROM pages CROSS JOIN context_block_page_entries entry USING(page_id)
WHERE entry.first_context_ordinal<=pages.upper_bound
