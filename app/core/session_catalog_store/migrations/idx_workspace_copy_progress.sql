CREATE INDEX idx_workspace_copy_progress
ON workspace_copy_entries (operation_id, catalog_revision)
WHERE source_main_thread_id IS NOT NULL
