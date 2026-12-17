ALTER TABLE tool_calls ADD COLUMN fork_missing_result_item_id TEXT
    CHECK(fork_missing_result_item_id IS NULL OR result_message_sequence IS NULL);

ALTER TABLE execution_queue ADD COLUMN result_batch TEXT;
ALTER TABLE execution_queue ADD COLUMN result_boundary_execution_id TEXT REFERENCES executions(execution_id)
    CHECK(result_boundary_execution_id IS NULL OR result_batch IS NOT NULL);

-- SQLite 的时间函数只保留毫秒。整秒和小数各自换算，保留原业务时间的微秒。
ALTER TABLE item_catalog ADD COLUMN created_at_utc_us INTEGER GENERATED ALWAYS AS (
    unixepoch(substr(created_at, 1, 19) ||
        CASE WHEN substr(created_at, -1) = 'Z' THEN 'Z' ELSE substr(created_at, -6) END
    ) * 1000000 +
    CASE WHEN substr(created_at, 20, 1) = '.'
        THEN CAST(round(CAST(substr(created_at, 20) AS REAL) * 1000000) AS INTEGER)
        ELSE 0
    END
) VIRTUAL NOT NULL;
CREATE INDEX item_catalog_created_at_seek ON item_catalog(created_at_utc_us, item_sequence);
CREATE UNIQUE INDEX IF NOT EXISTS tool_calls_fork_missing_result_item
    ON tool_calls(fork_missing_result_item_id) WHERE fork_missing_result_item_id IS NOT NULL;

CREATE INDEX execution_queue_pending_result_batch
    ON execution_queue(result_batch, composer_received_commit_id)
    WHERE phase='queued' AND result_batch IS NOT NULL;
CREATE INDEX execution_queue_pending_result_boundary
    ON execution_queue(result_boundary_execution_id, composer_received_commit_id)
    WHERE phase='queued' AND result_boundary_execution_id IS NOT NULL;
