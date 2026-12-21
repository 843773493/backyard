CREATE TABLE collaboration_maintenance (
    session_id TEXT PRIMARY KEY,
    after_revision INTEGER NOT NULL DEFAULT 0,
    first_retained INTEGER,
    dirty INTEGER NOT NULL DEFAULT 0,
    queued_at TEXT
);
CREATE INDEX collaboration_maintenance_due
    ON collaboration_maintenance(queued_at, session_id) WHERE queued_at IS NOT NULL;

CREATE TABLE collaboration_maintenance_bootstrap (
    id INTEGER PRIMARY KEY CHECK (id=1),
    after_session TEXT NOT NULL
);
INSERT INTO collaboration_maintenance_bootstrap VALUES (1, '');
