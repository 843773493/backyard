WITH replaced_items AS MATERIALIZED (
    SELECT json_extract(relation.target_ref, '$.target_id') AS item_id
    FROM canonical_item_relations AS relation
    WHERE relation.relation = 'replaces'
        AND json_extract(relation.target_ref, '$.target_kind') = 'canonical_item'
        AND EXISTS (
            SELECT 1 FROM context_view_items AS carrier
            JOIN item_catalog owner ON owner.item_id=carrier.item_id
            WHERE owner.item_sequence=relation.item_sequence AND carrier.view_id = :view_id
                AND carrier.visible = 1 AND carrier.source_kind = 'canonical'
                AND (:context_cutoff IS NULL OR carrier.context_selected = 1 AND carrier.context_ordinal <= :context_cutoff)
                AND (:commit_cutoff IS NULL OR source.commit_id <= :commit_cutoff)
        )
), replaced_groups AS MATERIALIZED (
    SELECT item.message_group_id FROM item_catalog AS item
    JOIN replaced_items AS replacement ON replacement.item_id = item.item_id
    WHERE item.message_group_id IS NOT NULL
), carriers AS NOT MATERIALIZED (
    SELECT refs.view_id, refs.block_ordinal, membership.logical_item_ordinal,
        item.item_sequence,item.item_id, item.message_group_id, item.projection_manifest_json,
        json_extract(item.projection_manifest_json, '$.projection_identity') AS identity,
        COALESCE(
            json_extract(item.projection_manifest_json, '$.projection_identity.model_call_id'),
            (SELECT json_extract(target_ref, '$.target_model_call_id') FROM canonical_item_relations replacement
             WHERE replacement.item_sequence = item.item_sequence AND relation = 'replaces'
                AND json_extract(target_ref, '$.target_kind') = 'projection_message'
                AND json_extract(target_ref, '$.target_model_call_id') IS NOT NULL
             ORDER BY relation_ordinal LIMIT 1)
        ) AS part_scope
    FROM context_view_item_blocks AS refs
    CROSS JOIN context_membership_items AS membership ON membership.block_id = refs.block_id
    CROSS JOIN item_catalog AS item ON item.item_sequence = membership.item_sequence
    WHERE refs.view_id = :view_id AND membership.visible = 1 AND membership.source_kind = 'canonical'
        AND refs.block_ordinal <= CASE WHEN :context_cutoff IS NULL THEN 9223372036854775807 ELSE (
            SELECT MAX(bounds.block_ordinal) FROM context_view_block_bounds AS bounds INDEXED BY view_block_context_cutoff
            WHERE bounds.view_id = :view_id AND bounds.first_context_ordinal <= :context_cutoff
        ) END
        AND (:context_cutoff IS NULL OR membership.context_selected = 1 AND membership.context_ordinal <= :context_cutoff)
        AND (:commit_cutoff IS NULL OR item.commit_id <= :commit_cutoff)
        AND item.item_id NOT IN (SELECT item_id FROM replaced_items)
        AND (item.message_group_id IS NULL OR item.message_group_id NOT IN (SELECT message_group_id FROM replaced_groups))
)
