ALTER TABLE operations ADD COLUMN domain TEXT NOT NULL DEFAULT 'directory' CHECK (domain IN ('directory', 'attachment'))
