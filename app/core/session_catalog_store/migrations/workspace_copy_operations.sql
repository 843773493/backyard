CREATE TABLE workspace_copy_operations (
    operation_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    source_workspace_id TEXT NOT NULL CHECK (source_workspace_id != workspace_id),
    source_catalog_revision INTEGER NOT NULL CHECK (source_catalog_revision >= 0),
    source_scope_json TEXT NOT NULL,
    cancelled INTEGER NOT NULL DEFAULT 0 CHECK (cancelled IN (0, 1))
)
