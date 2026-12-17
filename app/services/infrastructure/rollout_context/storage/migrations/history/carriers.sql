, needed_scopes AS MATERIALIZED (
    SELECT DISTINCT json_extract(projection_manifest_json, '$.projection_identity.model_call_id') AS scope
    FROM page_candidates
    WHERE json_extract(projection_manifest_json, '$.projection_identity.model_call_id') IS NOT NULL
), replacement_items AS MATERIALIZED (
    SELECT item_id FROM item_catalog
    WHERE json_extract(projection_manifest_json, '$.projection_identity.model_call_id') IN (SELECT scope FROM needed_scopes)
        AND json_array_length(projection_manifest_json, '$.projection_identity.content_part_refs') > 0
    UNION
    SELECT item.item_id FROM canonical_item_relations relation CROSS JOIN item_catalog item USING(item_sequence)
    WHERE relation.relation = 'replaces' AND json_extract(target_ref, '$.target_kind') = 'projection_message'
        AND json_extract(target_ref, '$.target_model_call_id') IN (SELECT scope FROM needed_scopes)
    UNION
    SELECT item.item_id FROM canonical_item_relations relation CROSS JOIN item_catalog item USING(item_sequence)
    WHERE relation.relation = 'replaces' AND json_extract(target_ref, '$.target_kind') = 'projection_message'
        AND json_extract(target_ref, '$.target_id') IN (
            SELECT json_extract(projection_manifest_json, '$.projection_identity.projection_message_id')
            FROM page_candidates
            WHERE json_extract(projection_manifest_json, '$.projection_identity.projection_message_id') IS NOT NULL
        )
), carriers AS MATERIALIZED (
    SELECT :view_id AS view_id, membership.logical_item_ordinal,
        item.item_id, item.item_sequence, item.projection_manifest_json,
        json_extract(item.projection_manifest_json, '$.projection_identity') AS identity,
        COALESCE(
            json_extract(item.projection_manifest_json, '$.projection_identity.model_call_id'),
            (SELECT json_extract(relation.value, '$.target_model_call_id')
             FROM json_each(item.projection_manifest_json, '$.provenance_relations') AS relation
             WHERE json_extract(relation.value, '$.relation') = 'replaces'
                AND json_extract(relation.value, '$.target_kind') = 'projection_message'
                AND json_extract(relation.value, '$.target_model_call_id') IS NOT NULL
             LIMIT 1)
        ) AS part_scope
    FROM (SELECT item_id FROM page_candidates UNION SELECT item_id FROM replacement_items) AS selected
    CROSS JOIN item_catalog AS item ON item.item_id = selected.item_id
    CROSS JOIN executions AS execution ON execution.execution_id = item.execution_id
    CROSS JOIN context_membership_items AS membership ON membership.item_sequence = item.item_sequence
    CROSS JOIN context_block_page_entries AS refs ON refs.block_id = membership.block_id
    WHERE {page_check} AND membership.visible = 1
        AND membership.source_kind = 'display_only'
        AND item.turn_id IS NULL AND execution.execution_origin = 'internal' AND execution.turn_id IS NULL
        AND NOT EXISTS (
            SELECT 1 FROM storage_commits admission
            WHERE admission.commit_kind = 'execution_admission'
                AND admission.subject_id = execution.execution_id
                AND admission.idempotency_key = 'internal-admission:' || execution.admission_idempotency_key
                AND json_extract(admission.metadata_json, '$.request_input.kind') = 'derived_reference'
        )
        AND +membership.logical_item_ordinal <= :snapshot_upper
        AND (:execution_id IS NULL OR execution.execution_id = :execution_id)
)
