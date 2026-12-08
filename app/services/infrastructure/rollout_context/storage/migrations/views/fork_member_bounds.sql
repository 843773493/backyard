-- 派生定位索引。原始成员、共享块和 view 引用仍由成员块 owner 保存。
CREATE TABLE IF NOT EXISTS context_view_block_bounds (
    view_id TEXT NOT NULL,
    block_ordinal INTEGER NOT NULL,
    block_id INTEGER NOT NULL,
    first_context_ordinal INTEGER NOT NULL,
    PRIMARY KEY(view_id,block_ordinal)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS view_block_context_cutoff
    ON context_view_block_bounds(view_id,first_context_ordinal,block_id);

CREATE TRIGGER IF NOT EXISTS view_block_bounds_insert AFTER INSERT ON context_view_item_blocks BEGIN
    INSERT INTO context_view_block_bounds
    SELECT NEW.view_id,NEW.block_ordinal,NEW.block_id,MIN(context_ordinal)
    FROM context_membership_items WHERE block_id=NEW.block_id AND visible=1 AND context_selected=1
    HAVING MIN(context_ordinal) IS NOT NULL;
END;
CREATE TRIGGER IF NOT EXISTS view_block_bounds_update AFTER UPDATE OF block_id ON context_view_item_blocks BEGIN
    DELETE FROM context_view_block_bounds WHERE view_id=OLD.view_id AND block_ordinal=OLD.block_ordinal;
    INSERT INTO context_view_block_bounds
    SELECT NEW.view_id,NEW.block_ordinal,NEW.block_id,MIN(context_ordinal)
    FROM context_membership_items WHERE block_id=NEW.block_id AND visible=1 AND context_selected=1
    HAVING MIN(context_ordinal) IS NOT NULL;
END;
CREATE TRIGGER IF NOT EXISTS view_block_bounds_delete AFTER DELETE ON context_view_item_blocks BEGIN
    DELETE FROM context_view_block_bounds WHERE view_id=OLD.view_id AND block_ordinal=OLD.block_ordinal;
END;

INSERT INTO context_view_block_bounds
SELECT refs.view_id,refs.block_ordinal,refs.block_id,MIN(member.context_ordinal)
FROM context_view_item_blocks refs CROSS JOIN context_membership_items member USING(block_id)
WHERE member.visible=1 AND member.context_selected=1
GROUP BY refs.view_id,refs.block_ordinal HAVING MIN(member.context_ordinal) IS NOT NULL;
