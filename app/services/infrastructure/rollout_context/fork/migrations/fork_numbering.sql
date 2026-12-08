CREATE TABLE fork_number_allocations (
    allocation_id INTEGER PRIMARY KEY,
    operation_key TEXT NOT NULL UNIQUE,
    number INTEGER NOT NULL CHECK (number > 0),
    default_title TEXT NOT NULL
);
