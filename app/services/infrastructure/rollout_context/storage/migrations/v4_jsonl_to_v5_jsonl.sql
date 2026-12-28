CREATE TEMP TABLE rollout_offsets (
    old_offset INTEGER PRIMARY KEY,
    old_length INTEGER NOT NULL,
    new_offset INTEGER NOT NULL,
    new_length INTEGER NOT NULL,
    protected_hash TEXT
);
