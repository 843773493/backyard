CREATE TEMP TABLE fork_item_offsets(old_offset INTEGER PRIMARY KEY,old_end INTEGER NOT NULL UNIQUE,new_offset INTEGER,new_end INTEGER)
