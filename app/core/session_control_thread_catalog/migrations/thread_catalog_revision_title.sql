CREATE TRIGGER IF NOT EXISTS thread_catalog_revision_title
AFTER UPDATE OF display_title ON thread_catalog
WHEN OLD.display_title IS NOT NEW.display_title
BEGIN
    UPDATE thread_catalog_metadata SET revision=revision+1 WHERE id=1;
END;
