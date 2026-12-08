INSERT INTO thread_creation_records (
    thread_creation_idempotency_key, state, preimage_hash, delegation_id, child_thread_id,
    final_relative_locator, staging_locator, artifact_manifest, artifact_manifest_hash,
    graph_binding, capability_profile, task_seed, task_reference, owner_session_lifecycle_generation,
    catalog_precondition_revision, collaboration_precondition_revision, membership_preimage_hash,
    initial_state, admission_intent, abort_reason, child_created_at, record_created_at, record_updated_at,
    purpose, request_intent_json, fork_delivery_request_id, fork_completion_json, initial_agent_id,
    initial_model_plan_id
)
SELECT
    thread_creation_idempotency_key, state, preimage_hash, delegation_id, child_thread_id,
    final_relative_locator, staging_locator, artifact_manifest, artifact_manifest_hash,
    graph_binding, capability_profile, task_seed, task_reference, owner_session_lifecycle_generation,
    catalog_precondition_revision, collaboration_precondition_revision, membership_preimage_hash,
    initial_state, admission_intent, abort_reason, child_created_at, record_created_at, record_updated_at,
    purpose, request_intent_json, fork_delivery_request_id, fork_completion_json, initial_agent_id,
    initial_model_plan_id
FROM thread_creation_records_v26;
