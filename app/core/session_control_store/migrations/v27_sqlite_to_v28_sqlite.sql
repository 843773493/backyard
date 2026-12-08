ALTER TABLE thread_catalog ADD COLUMN display_title TEXT
    CHECK (display_title IS NULL OR (kind='child' AND length(display_title)>0));
