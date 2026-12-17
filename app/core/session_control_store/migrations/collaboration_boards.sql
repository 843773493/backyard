CREATE TABLE IF NOT EXISTS collaboration_boards (
        team_id TEXT PRIMARY KEY, version INTEGER NOT NULL CHECK(version >= 1),
        task_version INTEGER NOT NULL CHECK(task_version BETWEEN 1 AND version),
        board_json TEXT NOT NULL)
