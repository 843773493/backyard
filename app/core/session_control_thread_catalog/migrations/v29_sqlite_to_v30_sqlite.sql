ALTER TABLE thread_catalog ADD COLUMN deletion_revision INTEGER CHECK (deletion_revision > 0);
ALTER TABLE thread_catalog_metadata ADD COLUMN retired_queue_revision INTEGER NOT NULL DEFAULT 0 CHECK (retired_queue_revision >= 0);

CREATE TABLE thread_delete_operations (
    gateway_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    expected_session_revision INTEGER NOT NULL,
    expected_thread_revision INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('rejected', 'deleting', 'completed')),
    receipt_revision INTEGER NOT NULL DEFAULT 1,
    committed_revision INTEGER,
    resources_drained INTEGER NOT NULL DEFAULT 0 CHECK (resources_drained IN (0, 1)),
    error_code TEXT,
    error_detail TEXT,
    PRIMARY KEY (gateway_id, actor, operation_id)
);

CREATE UNIQUE INDEX thread_delete_committed_target ON thread_delete_operations(thread_id)
WHERE committed_revision IS NOT NULL;

CREATE INDEX thread_delete_pending ON thread_delete_operations(thread_id) WHERE state = 'deleting';
