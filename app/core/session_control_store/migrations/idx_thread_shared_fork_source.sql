CREATE INDEX IF NOT EXISTS idx_thread_shared_fork_source ON thread_creation_records (
    json_extract(fork_completion_json, '$.shared_prefix.source_thread_id'), state, child_thread_id
)
WHERE json_extract(fork_completion_json, '$.shared_prefix.has_dependencies') = 1
