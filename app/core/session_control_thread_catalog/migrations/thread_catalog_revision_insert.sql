CREATE TRIGGER thread_catalog_revision_insert
AFTER INSERT ON thread_catalog
BEGIN
    UPDATE thread_catalog_metadata SET revision = revision + 1 WHERE id = 1;
    SELECT CASE WHEN changes() != 1 THEN RAISE(ABORT, 'thread catalog revision row missing') END;
END
