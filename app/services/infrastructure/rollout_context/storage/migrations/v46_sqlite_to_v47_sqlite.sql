-- 历史定位只需要文本存在、截断和工具调用三个标志，正文归 canonical Item。
ALTER TABLE message_projections RENAME TO message_projections_v46;
CREATE TABLE message_projections (
    message_sequence INTEGER PRIMARY KEY,
    has_visible_text INTEGER NOT NULL CHECK(has_visible_text IN (0,1)),
    visible_text_truncated INTEGER NOT NULL CHECK(visible_text_truncated IN (0,1)),
    has_tool_calls INTEGER NOT NULL CHECK(has_tool_calls IN (0,1))
);
INSERT INTO message_projections
SELECT message_sequence,
       COALESCE(TRIM(visible_text, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)), '') <> '',
       visible_text_truncated, has_tool_calls
FROM message_projections_v46;
DROP TABLE message_projections_v46;

-- Fork 前缀的范围键附在原 view/block 关系上，复用同一份 view ID 和 block ID。
DROP TRIGGER view_block_bounds_insert;
DROP TRIGGER view_block_bounds_update;
DROP TRIGGER view_block_bounds_delete;
ALTER TABLE context_view_item_blocks ADD COLUMN first_context_ordinal INTEGER;
UPDATE context_view_item_blocks AS refs
SET first_context_ordinal = (
    SELECT MIN(member.context_ordinal) FROM context_membership_items AS member
    WHERE member.block_id=refs.block_id AND member.visible=1 AND member.context_selected=1
);
DROP TABLE context_view_block_bounds;
CREATE INDEX view_block_context_cutoff
ON context_view_item_blocks(view_id,first_context_ordinal,block_id)
WHERE first_context_ordinal IS NOT NULL;
CREATE TRIGGER view_block_bounds_insert AFTER INSERT ON context_view_item_blocks BEGIN
    UPDATE context_view_item_blocks SET first_context_ordinal = (
        SELECT MIN(context_ordinal) FROM context_membership_items
        WHERE block_id=NEW.block_id AND visible=1 AND context_selected=1
    ) WHERE view_id=NEW.view_id AND block_ordinal=NEW.block_ordinal;
END;
CREATE TRIGGER view_block_bounds_update AFTER UPDATE OF block_id ON context_view_item_blocks BEGIN
    UPDATE context_view_item_blocks SET first_context_ordinal = (
        SELECT MIN(context_ordinal) FROM context_membership_items
        WHERE block_id=NEW.block_id AND visible=1 AND context_selected=1
    ) WHERE view_id=NEW.view_id AND block_ordinal=NEW.block_ordinal;
END;
