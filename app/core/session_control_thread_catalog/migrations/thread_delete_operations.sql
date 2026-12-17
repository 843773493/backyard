CREATE TABLE thread_delete_operations (
    gateway_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    expected_session_revision INTEGER NOT NULL,
    expected_thread_revision INTEGER NOT NULL,
    preview_operation_id TEXT,
    impact_tree_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('confirmation_required', 'rejected', 'deleting', 'completed')),
    receipt_revision INTEGER NOT NULL DEFAULT 1,
    committed_revision INTEGER UNIQUE,
    cleanup_index INTEGER NOT NULL DEFAULT 0 CHECK (cleanup_index >= 0),
    resources_drained INTEGER NOT NULL DEFAULT 0 CHECK (resources_drained IN (0, 1)),
    error_code TEXT,
    error_detail TEXT,
    PRIMARY KEY (gateway_id, actor, operation_id)
);

CREATE INDEX thread_delete_pending ON thread_delete_operations(thread_id) WHERE state = 'deleting';
