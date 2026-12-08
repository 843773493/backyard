CREATE INDEX IF NOT EXISTS idx_thread_catalog_archived
ON thread_catalog(thread_id)
WHERE kind = 'child' AND archived_at IS NOT NULL
