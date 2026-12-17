CREATE TABLE thread_notice_acknowledgements (
    revision INTEGER PRIMARY KEY,
    notice_id TEXT NOT NULL UNIQUE
);
