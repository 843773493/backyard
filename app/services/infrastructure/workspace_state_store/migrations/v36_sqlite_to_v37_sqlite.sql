CREATE TABLE thread_recovery_candidates (
    session_id TEXT NOT NULL CHECK(length(session_id)>0),
    thread_id TEXT NOT NULL CHECK(length(thread_id)>0),
    PRIMARY KEY (session_id, thread_id)
) WITHOUT ROWID;

CREATE TABLE thread_recovery_coverage (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    after_session TEXT
);
INSERT INTO thread_recovery_coverage VALUES (1, '');

CREATE TABLE communication_observation_expiry (
    session_id TEXT PRIMARY KEY,
    due_at TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX communication_observation_due ON communication_observation_expiry(due_at, session_id);
