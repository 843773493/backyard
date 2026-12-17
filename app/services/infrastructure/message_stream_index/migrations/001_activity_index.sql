CREATE TABLE activity_streams (
    stream_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    execution_id TEXT,
    is_current INTEGER NOT NULL DEFAULT 0 CHECK (is_current IN (0, 1))
) WITHOUT ROWID;

CREATE UNIQUE INDEX activity_current_turn
    ON activity_streams (thread_id, turn_id) WHERE is_current = 1;

CREATE TABLE failed_activities (
    stream_id TEXT NOT NULL REFERENCES activity_streams(stream_id),
    position INTEGER NOT NULL,
    notice_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('failed', 'unknown')),
    message TEXT,
    PRIMARY KEY (stream_id, notice_id)
) WITHOUT ROWID;

CREATE UNIQUE INDEX activity_notice_order ON failed_activities (stream_id, position);
