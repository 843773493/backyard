CREATE TABLE workspace_copy_entries (
    operation_id TEXT NOT NULL REFERENCES workspace_copy_operations (operation_id),
    source_node_id TEXT NOT NULL,
    source_revision INTEGER,
    source_main_thread_id TEXT,
    target_node_id TEXT NOT NULL UNIQUE,
    target_parent_id TEXT REFERENCES workspace_copy_entries (target_node_id),
    target_main_thread_id TEXT UNIQUE,
    display_name TEXT NOT NULL,
    archived_at TEXT,
    catalog_revision INTEGER,
    error TEXT,
    retryable INTEGER NOT NULL DEFAULT 0 CHECK (retryable IN (0, 1)),
    PRIMARY KEY (operation_id, source_node_id),
    CHECK (archived_at IS NULL OR target_main_thread_id IS NOT NULL)
)
