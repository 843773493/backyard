ALTER TABLE thread_catalog ADD COLUMN directory_pending TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_accepted_at TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_sort_at TEXT GENERATED ALWAYS AS (COALESCE(directory_accepted_at,created_at)) VIRTUAL;
ALTER TABLE thread_catalog ADD COLUMN directory_turn_id TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_job_id TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_execution_id TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_phase TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_outcome TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_paused INTEGER NOT NULL DEFAULT 0 CHECK (directory_paused IN (0,1));
ALTER TABLE thread_catalog ADD COLUMN directory_report_id TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_report_outcome TEXT;
ALTER TABLE thread_catalog ADD COLUMN directory_report_turn_id TEXT;
ALTER TABLE thread_catalog_metadata ADD COLUMN directory_revision INTEGER NOT NULL DEFAULT 0 CHECK (directory_revision >= 0);

CREATE INDEX thread_directory_pending ON thread_catalog(thread_id)
WHERE directory_pending IS NOT NULL AND deletion_revision IS NULL;

CREATE INDEX thread_directory_page ON thread_catalog(directory_sort_at DESC, thread_id DESC)
WHERE kind='child' AND archived_at IS NULL AND deletion_revision IS NULL;

CREATE TRIGGER thread_directory_order
AFTER UPDATE OF directory_accepted_at, archived_at, deletion_revision ON thread_catalog
WHEN OLD.kind='child' AND (
    OLD.archived_at IS NOT NEW.archived_at OR OLD.deletion_revision IS NOT NEW.deletion_revision
    OR (OLD.archived_at IS NULL AND OLD.deletion_revision IS NULL AND OLD.directory_sort_at IS NOT NEW.directory_sort_at)
)
BEGIN
    UPDATE thread_catalog_metadata SET directory_revision=directory_revision+1 WHERE id=1;
END;

CREATE TRIGGER thread_directory_insert
AFTER INSERT ON thread_catalog WHEN NEW.kind='child'
BEGIN
    UPDATE thread_catalog_metadata SET directory_revision=directory_revision+1 WHERE id=1;
END;
