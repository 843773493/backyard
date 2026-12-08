CREATE TABLE transfer_files (
    ordinal INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    size_bytes INTEGER CHECK (size_bytes >= 0)
);
