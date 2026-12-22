CREATE TABLE thread_idle_periods (
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    boundary_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    config_cursor INTEGER NOT NULL,
    run_generation TEXT NOT NULL,
    settled_at REAL NOT NULL,
    settled_tick REAL NOT NULL,
    due_at REAL NOT NULL,
    trigger TEXT NOT NULL CHECK (trigger IN ('at_deadline', 'next_activity')),
    entered_by TEXT,
    timer_consumed INTEGER NOT NULL DEFAULT 0 CHECK (timer_consumed IN (0, 1)),
    request_checked INTEGER NOT NULL DEFAULT 0 CHECK (request_checked IN (0, 1)),
    selection_revision INTEGER NOT NULL DEFAULT 1 CHECK (selection_revision >= 1),
    PRIMARY KEY (session_id, thread_id)
) WITHOUT ROWID;

CREATE INDEX thread_idle_deadline ON thread_idle_periods (due_at, session_id, thread_id)
    WHERE trigger = 'at_deadline' AND entered_by IS NULL AND timer_consumed = 0;

CREATE TABLE thread_fork_idle_timing (
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    creation_id TEXT NOT NULL,
    quiet_seconds INTEGER CHECK (quiet_seconds > 0),
    trigger TEXT CHECK (trigger IN ('at_deadline', 'next_activity')),
    CHECK ((quiet_seconds IS NULL) = (trigger IS NULL)),
    PRIMARY KEY (session_id, thread_id)
) WITHOUT ROWID;
