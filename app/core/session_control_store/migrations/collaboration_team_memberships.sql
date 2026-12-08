CREATE TABLE IF NOT EXISTS collaboration_team_memberships (
    child_thread_id TEXT PRIMARY KEY REFERENCES thread_catalog(thread_id) ON DELETE CASCADE,
    team_id TEXT NOT NULL REFERENCES collaboration_boards(team_id),
    registered_revision INTEGER NOT NULL UNIQUE CHECK (registered_revision > 0),
    delegation_id TEXT UNIQUE REFERENCES collaboration_members(delegation_id),
    role TEXT NOT NULL,
    work_mode TEXT NOT NULL CHECK (work_mode IN ('write', 'read_only')),
    registered_at TEXT NOT NULL
)
