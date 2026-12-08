CREATE TABLE thread_archive_operations (
    sequence INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES thread_catalog(thread_id),
    gateway_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    archived INTEGER NOT NULL CHECK (archived IN (0, 1)),
    session_node_revision INTEGER NOT NULL,
    thread_catalog_revision INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'committed', 'rejected')),
    receipt_revision INTEGER NOT NULL DEFAULT 1,
    error_detail TEXT,
    UNIQUE(thread_id, gateway_id, actor, operation_id)
)
