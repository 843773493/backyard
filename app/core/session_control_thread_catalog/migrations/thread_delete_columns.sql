ALTER TABLE thread_catalog ADD COLUMN deletion_revision INTEGER CHECK (deletion_revision > 0);
ALTER TABLE thread_catalog_metadata ADD COLUMN retired_queue_revision INTEGER NOT NULL DEFAULT 0 CHECK (retired_queue_revision >= 0);
