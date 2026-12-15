ALTER TABLE activity_streams ADD COLUMN job_id TEXT;
ALTER TABLE activity_streams ADD COLUMN terminal_commit_id INTEGER;
ALTER TABLE activity_streams ADD COLUMN terminal_outcome TEXT;
ALTER TABLE activity_streams ADD COLUMN retire_after INTEGER;
ALTER TABLE activity_streams ADD COLUMN process_files INTEGER;
ALTER TABLE activity_streams ADD COLUMN retirement_state INTEGER NOT NULL DEFAULT 0
    CHECK (retirement_state IN (0, 1, 2));

CREATE UNIQUE INDEX activity_execution_stream
    ON activity_streams (thread_id, turn_id, execution_id) WHERE execution_id IS NOT NULL;

CREATE INDEX activity_retirement_due
    ON activity_streams (retire_after, stream_id) WHERE retirement_state < 2 AND retire_after IS NOT NULL;

CREATE INDEX activity_retained_streams
    ON activity_streams (stream_id) WHERE retirement_state = 0;
