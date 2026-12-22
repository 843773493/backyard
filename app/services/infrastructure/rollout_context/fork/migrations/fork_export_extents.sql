CREATE TABLE frozen.fork_export_extents (
    target_offset INTEGER PRIMARY KEY,
    source_offset INTEGER NOT NULL,
    byte_length INTEGER NOT NULL CHECK (byte_length > 0)
)
