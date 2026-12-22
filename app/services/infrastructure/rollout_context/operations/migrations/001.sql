CREATE TABLE history_prune_due (
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    token TEXT NOT NULL,
    PRIMARY KEY (session_id, thread_id)
) STRICT, WITHOUT ROWID;

CREATE INDEX history_prune_due_order
ON history_prune_due (due_at, session_id, thread_id);

CREATE TABLE history_prune_bootstrap (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL
) STRICT;

INSERT INTO history_prune_bootstrap VALUES (1, '', '');
