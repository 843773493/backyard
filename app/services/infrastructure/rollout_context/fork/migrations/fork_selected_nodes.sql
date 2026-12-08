CREATE TEMP TABLE fork_selected_nodes(
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    canonical_item_id TEXT,
    canonical_path TEXT,
    canonical_value_hash TEXT,
    PRIMARY KEY(session_id,thread_id,node_id)
) WITHOUT ROWID;
CREATE INDEX temp.fork_canonical_node_items ON fork_selected_nodes(canonical_item_id)
WHERE canonical_item_id IS NOT NULL;
