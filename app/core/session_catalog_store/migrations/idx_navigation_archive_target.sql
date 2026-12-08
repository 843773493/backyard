CREATE INDEX IF NOT EXISTS idx_navigation_archive_target
ON navigation_mutation_records(target_node_id, queue_seq DESC)
WHERE kind IN ('archive_session', 'restore_session')
