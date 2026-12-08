ALTER TABLE thread_catalog ADD COLUMN archived_at TEXT CHECK (kind = 'child' OR archived_at IS NULL)
