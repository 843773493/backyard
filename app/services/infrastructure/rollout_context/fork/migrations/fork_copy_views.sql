CREATE TEMP TABLE fork_copy_views(
    view_id TEXT PRIMARY KEY,
    copy_membership INTEGER NOT NULL DEFAULT 1
) WITHOUT ROWID
