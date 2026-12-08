WITH RECURSIVE
    records AS (
        SELECT session_id, workspace_id, state,
            CASE WHEN json_extract(request_intent_json, '$.capture_decision.capture_owner') = 'local'
                THEN json_extract(request_intent_json, '$.source_session_id') END AS source_id
        FROM session_creation_records_v15
    ),
    lineage(origin, workspace_id, session_id, source_id) AS (
        SELECT session_id, workspace_id, session_id, source_id FROM records
        UNION
        SELECT child.origin, parent.workspace_id, parent.session_id, parent.source_id
        FROM lineage AS child JOIN records AS parent
          ON parent.session_id = child.source_id AND parent.workspace_id = child.workspace_id
        WHERE parent.state = 'published'
    ),
    affinity AS (
        SELECT branch.origin, branch.session_id
        FROM lineage AS branch
        LEFT JOIN records AS parent
          ON parent.session_id = branch.source_id AND parent.workspace_id = branch.workspace_id
         AND parent.state = 'published'
        WHERE parent.session_id IS NULL
    )
INSERT INTO session_creation_records (
    session_creation_idempotency_key, session_id, model_cache_affinity_id, main_thread_id,
    workspace_id, parent_node_id, display_name, title_source, purpose, graph_id,
    graph_revision, graph_schema_hash, capability_profile_hash, session_metadata_json,
    request_intent_json, fork_delivery_request_id, created_at, storage_relative_locator,
    preimage_hash, parent_revision, state, abort_reason, record_created_at, record_updated_at
)
SELECT
    record.session_creation_idempotency_key, record.session_id, affinity.session_id, record.main_thread_id,
    record.workspace_id, record.parent_node_id, record.display_name, record.title_source,
    record.purpose, record.graph_id, record.graph_revision, record.graph_schema_hash,
    record.capability_profile_hash, record.session_metadata_json, record.request_intent_json,
    record.fork_delivery_request_id, record.created_at, record.storage_relative_locator,
    record.preimage_hash, record.parent_revision, record.state, record.abort_reason,
    record.record_created_at, record.record_updated_at
FROM session_creation_records_v15 AS record
LEFT JOIN affinity ON affinity.origin = record.session_id;

INSERT INTO fork_source_captures (
    copy_operation_id, creation_key, source_session_id, source_thread_id, target_session_id,
    target_thread_id, snapshot_id, snapshot_relative_locator, fork_id, materialization_id,
    request_json, preimage_hash, state, snapshot_sha256, marker_sha256, source_point_json,
    abort_reason, export_release_state, export_release_error, export_release_receipt_json
)
SELECT
    copy_operation_id, creation_key, source_session_id, source_thread_id, target_session_id,
    target_thread_id, snapshot_id, snapshot_relative_locator, fork_id, materialization_id,
    request_json, preimage_hash, state, snapshot_sha256, marker_sha256, source_point_json,
    abort_reason, export_release_state, export_release_error, export_release_receipt_json
FROM fork_source_captures_v15;
