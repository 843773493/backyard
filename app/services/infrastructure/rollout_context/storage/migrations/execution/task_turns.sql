CREATE TABLE IF NOT EXISTS database_meta (
    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id = 1), rollout_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL, thread_id TEXT NOT NULL, schema_version INTEGER NOT NULL,
    message_format_version INTEGER NOT NULL, database_state TEXT NOT NULL,
    last_commit_id INTEGER, last_message_sequence INTEGER NOT NULL,
    last_control_sequence INTEGER NOT NULL, committed_jsonl_offset INTEGER NOT NULL,
    active_branch_id TEXT, projection_epoch INTEGER NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    rollout_format_version INTEGER NOT NULL DEFAULT 4,
    last_item_sequence INTEGER NOT NULL DEFAULT 0,
    history_view_revision INTEGER NOT NULL DEFAULT 0,
    source_overlay_epoch INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS turn_acceptances (
    accepted_ingress_id TEXT UNIQUE,
    acceptance_idempotency_key TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL UNIQUE,
    payload_hash TEXT NOT NULL,
    source_session_id TEXT,
    source_accepted_ingress_id TEXT,
    source_acceptance_idempotency_key TEXT,
    identity_origin TEXT NOT NULL,
    task_trigger TEXT CHECK(task_trigger IN ('goal','automation','seed','delegation','communication','follow_up')),
    created_at TEXT NOT NULL,
    UNIQUE(session_id, thread_id, accepted_ingress_id),
    UNIQUE(session_id, thread_id, acceptance_idempotency_key),
    UNIQUE(session_id, thread_id, turn_id)
);

CREATE TABLE IF NOT EXISTS turn_records (
    turn_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    turn_ordinal INTEGER NOT NULL UNIQUE,
    source_branch_id TEXT NOT NULL,
    root_input_item_id TEXT NOT NULL UNIQUE,
    root_input_item_sequence INTEGER,
    accepted_ingress_id TEXT UNIQUE,
    acceptance_idempotency_key TEXT NOT NULL UNIQUE,
    initial_execution_id TEXT NOT NULL UNIQUE,
    last_execution_id TEXT,
    status TEXT NOT NULL,
    final_item_id TEXT,
    replay_of_turn_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(session_id, thread_id, turn_id)
);

CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    turn_id TEXT,
    execution_origin TEXT NOT NULL CHECK(execution_origin IN ('turn','internal')),
    job_id TEXT NOT NULL CHECK(length(job_id) > 0),
    admission_idempotency_key TEXT NOT NULL CHECK(length(admission_idempotency_key) > 0),
    admission_payload_hash TEXT NOT NULL CHECK(
        length(admission_payload_hash) = 78
        AND substr(admission_payload_hash, 1, 14) = 'sha256:jcs:v1:'
    ),
    attempt INTEGER NOT NULL,
    execution_ordinal INTEGER NOT NULL DEFAULT 1,
    accepted_ingress_id TEXT,
    outcome TEXT NOT NULL,
    resumed_from_execution_id TEXT,
    replay_of_execution_id TEXT,
    model_plan_binding_json TEXT CHECK(model_plan_binding_json IS NULL OR json_valid(model_plan_binding_json)),
    first_model_call_id TEXT,
    last_model_call_id TEXT,
    started_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (execution_origin = 'turn' AND turn_id IS NOT NULL)
        OR
        (execution_origin = 'internal' AND turn_id IS NULL AND accepted_ingress_id IS NULL)
    ),
    UNIQUE(session_id, thread_id, turn_id, attempt),
    UNIQUE(session_id, thread_id, execution_id),
    UNIQUE(session_id, thread_id, admission_idempotency_key)
);

CREATE INDEX IF NOT EXISTS executions_turn_index ON executions(turn_id, attempt);

CREATE INDEX IF NOT EXISTS executions_owner_index ON executions(session_id, thread_id, turn_id, attempt);

CREATE INDEX IF NOT EXISTS executions_internal_history_index
    ON executions(session_id, thread_id, execution_origin, created_at);

CREATE INDEX IF NOT EXISTS turn_records_owner_index ON turn_records(session_id, thread_id, turn_ordinal);

CREATE INDEX IF NOT EXISTS turn_acceptances_owner_index ON turn_acceptances(session_id, thread_id, accepted_ingress_id);

CREATE INDEX IF NOT EXISTS turn_records_ordinal_index ON turn_records(turn_ordinal);

CREATE INDEX IF NOT EXISTS turn_records_ingress_index ON turn_records(accepted_ingress_id);

CREATE TRIGGER IF NOT EXISTS execution_queue_terminal
AFTER UPDATE OF outcome ON executions
WHEN NEW.outcome<>'unknown'
BEGIN
    UPDATE execution_queue SET phase='terminal', updated_at=NEW.updated_at
        WHERE execution_id=NEW.execution_id AND phase<>'terminal';
END;
