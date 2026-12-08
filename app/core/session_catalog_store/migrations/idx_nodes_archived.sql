CREATE INDEX IF NOT EXISTS idx_nodes_archived ON nodes(archived_at DESC, node_id)
WHERE state = 'active' AND archived_at IS NOT NULL
