WITH page_candidates AS MATERIALIZED (
    SELECT :view_id AS view_id, refs.block_ordinal, membership.logical_item_ordinal,
        item.item_id, item.projection_manifest_json
    FROM context_membership_items AS membership INDEXED BY visible_internal_history_position
    CROSS JOIN context_block_page_entries AS refs ON refs.block_id = membership.block_id
    CROSS JOIN item_catalog AS item ON item.item_sequence = membership.item_sequence
    CROSS JOIN executions AS execution ON execution.execution_id = item.execution_id
    WHERE {page_check}
        AND membership.visible = 1 AND membership.source_kind = 'display_only'
        AND item.turn_id IS NULL AND execution.execution_origin = 'internal'
        AND execution.turn_id IS NULL
        AND NOT EXISTS (
            SELECT 1 FROM storage_commits admission
            WHERE admission.commit_kind = 'execution_admission'
                AND admission.subject_id = execution.execution_id
                AND admission.idempotency_key = 'internal-admission:' || execution.admission_idempotency_key
                AND json_extract(admission.metadata_json, '$.request_input.kind') = 'derived_reference'
        )
        AND membership.logical_item_ordinal <= :upper
        AND (:execution_id IS NULL OR execution.execution_id = :execution_id)
        {page_predicates}
    ORDER BY membership.logical_item_ordinal {order}
    LIMIT :candidate_limit
)
