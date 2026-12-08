CREATE TRIGGER thread_catalog_revision_archive
AFTER UPDATE OF archived_at ON thread_catalog
WHEN OLD.archived_at IS NOT NEW.archived_at
BEGIN
    UPDATE thread_catalog_metadata SET revision = revision + 1 WHERE id = 1;
    SELECT CASE WHEN changes() != 1 THEN RAISE(ABORT, 'thread catalog revision row missing') END;
END
