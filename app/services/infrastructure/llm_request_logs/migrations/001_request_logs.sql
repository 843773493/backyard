CREATE TABLE metadata (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    generation TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    last_file_ns INTEGER NOT NULL DEFAULT 0
);
INSERT INTO metadata(singleton, generation) VALUES (1, lower(hex(randomblob(16))));

CREATE TABLE log_groups (
    thread_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    kept_records INTEGER NOT NULL DEFAULT 0,
    kept_bytes INTEGER NOT NULL DEFAULT 0,
    pending_records INTEGER,
    pending_bytes INTEGER,
    recovery_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, purpose)
) WITHOUT ROWID;
CREATE INDEX pending_log_groups ON log_groups(recovery_order, thread_id, purpose) WHERE pending_records IS NOT NULL;

CREATE TABLE records (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name TEXT NOT NULL UNIQUE,
    recorded_at INTEGER NOT NULL,
    logged_at INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    content_version TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    job_id TEXT NOT NULL,
    published_revision INTEGER,
    state TEXT NOT NULL CHECK (state IN ('staging', 'visible', 'retired'))
);
CREATE INDEX records_page ON records(sequence) WHERE state = 'visible';
CREATE INDEX records_window ON records(thread_id, purpose, state, sequence);
CREATE UNIQUE INDEX records_staged ON records(thread_id, purpose) WHERE state = 'staging';

CREATE TABLE locations (
    sequence INTEGER NOT NULL REFERENCES records(sequence) ON DELETE CASCADE,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('model_call', 'message')),
    identity TEXT NOT NULL,
    PRIMARY KEY (thread_id, kind, identity, sequence)
) WITHOUT ROWID;
CREATE INDEX locations_record ON locations(sequence);

CREATE TRIGGER record_visible AFTER UPDATE OF state ON records
WHEN NEW.state = 'visible' AND OLD.state = 'staging'
BEGIN
    UPDATE log_groups SET kept_records=kept_records+1, kept_bytes=kept_bytes+NEW.size_bytes
    WHERE thread_id=NEW.thread_id AND purpose=NEW.purpose;
END;

CREATE TRIGGER record_retired AFTER UPDATE OF state ON records
WHEN NEW.state = 'retired' AND OLD.state = 'visible'
BEGIN
    UPDATE log_groups SET kept_records=kept_records-1, kept_bytes=kept_bytes-OLD.size_bytes
    WHERE thread_id=NEW.thread_id AND purpose=NEW.purpose;
END;
