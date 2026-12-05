CREATE INDEX item_catalog_turnless_execution_index
    ON item_catalog(execution_id)
    WHERE turn_id IS NULL;
