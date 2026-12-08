CREATE TEMP TABLE previous_database_meta AS SELECT * FROM database_meta;
CREATE TEMP TABLE previous_turn_acceptances AS SELECT * FROM turn_acceptances;
CREATE TEMP TABLE previous_turn_records AS SELECT * FROM turn_records;
CREATE TEMP TABLE previous_executions AS SELECT * FROM executions;
DROP TABLE executions;
DROP TABLE turn_records;
DROP TABLE turn_acceptances;
DROP TABLE database_meta;

-- TASK_TURN_SCHEMA

INSERT INTO database_meta (
    singleton_id, rollout_id, session_id, thread_id, schema_version, message_format_version, database_state,
    last_commit_id, last_message_sequence, last_control_sequence, committed_jsonl_offset, active_branch_id,
    projection_epoch, created_at, updated_at, rollout_format_version, last_item_sequence, history_view_revision,
    source_overlay_epoch
) SELECT singleton_id, rollout_id, session_id, thread_id, schema_version, message_format_version, database_state,
    last_commit_id, last_message_sequence, last_control_sequence, committed_jsonl_offset, active_branch_id,
    projection_epoch, created_at, updated_at, 4, last_item_sequence, history_view_revision, source_overlay_epoch
FROM previous_database_meta;

INSERT INTO turn_acceptances (
    accepted_ingress_id, acceptance_idempotency_key, session_id, thread_id, turn_id, payload_hash,
    source_session_id, source_accepted_ingress_id, source_acceptance_idempotency_key, identity_origin, created_at
) SELECT accepted_ingress_id, acceptance_idempotency_key, session_id, thread_id, turn_id, payload_hash,
    source_session_id, source_accepted_ingress_id, source_acceptance_idempotency_key, identity_origin, created_at
FROM previous_turn_acceptances;

INSERT INTO turn_records SELECT * FROM previous_turn_records;

INSERT INTO executions (
    execution_id, session_id, thread_id, turn_id, execution_origin, job_id, admission_idempotency_key,
    admission_payload_hash, attempt, execution_ordinal, accepted_ingress_id, outcome, resumed_from_execution_id,
    replay_of_execution_id, model_plan_binding_json, first_model_call_id, last_model_call_id, created_at, updated_at
) SELECT execution_id, session_id, thread_id, turn_id,
    CASE execution_origin WHEN 'user_turn' THEN 'turn' ELSE execution_origin END, job_id, admission_idempotency_key,
    admission_payload_hash, attempt, execution_ordinal, accepted_ingress_id, outcome, resumed_from_execution_id,
    replay_of_execution_id, model_plan_binding_json, first_model_call_id, last_model_call_id, created_at, updated_at
FROM previous_executions;

DROP TABLE previous_executions;
DROP TABLE previous_turn_records;
DROP TABLE previous_turn_acceptances;
DROP TABLE previous_database_meta;
