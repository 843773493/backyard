ALTER TABLE nodes ADD COLUMN archived_at TEXT CHECK (kind = 'session' OR archived_at IS NULL)
