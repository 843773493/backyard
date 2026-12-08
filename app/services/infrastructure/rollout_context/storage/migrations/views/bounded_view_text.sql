-- 可阅读的三类上下文位置；不复制正文或全量成员。
CREATE VIEW context_text_members AS
SELECT member.block_id, member.item_id, member.logical_item_ordinal,
    CASE projection.phase WHEN 'user_input' THEN 'question'
        WHEN 'summary' THEN 'summary' ELSE 'previous_reply' END AS facet
FROM context_membership_items member CROSS JOIN item_projections projection USING(item_id)
WHERE member.visible=1 AND projection.status='completed'
    AND (projection.phase='user_input'
         OR (projection.phase='final_answer' AND substr(projection.content,1,4)<>'[拒绝]')
         OR (projection.phase='summary' AND member.context_selected=1))
    AND projection.content_length>0;

-- 共享块的索引只在写新成员／现有成员成为最终答复时维护。复制旧块引用不重新读历史成员。
CREATE TABLE context_block_text_bounds (
    block_id INTEGER NOT NULL REFERENCES context_membership_blocks(block_id) ON DELETE CASCADE,
    facet TEXT NOT NULL,
    first_ordinal INTEGER NOT NULL,
    PRIMARY KEY(block_id,facet)
) WITHOUT ROWID;
CREATE TRIGGER context_block_text_insert AFTER INSERT ON context_membership_items BEGIN
    INSERT INTO context_block_text_bounds
    SELECT NEW.block_id,facet,NEW.logical_item_ordinal
    FROM context_text_members
    WHERE block_id=NEW.block_id AND logical_item_ordinal=NEW.logical_item_ordinal
    ON CONFLICT(block_id,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
END;

CREATE TABLE context_view_text_bounds (
    view_id TEXT NOT NULL,
    block_ordinal INTEGER NOT NULL,
    facet TEXT NOT NULL,
    first_ordinal INTEGER NOT NULL,
    PRIMARY KEY(view_id,block_ordinal,facet)
) WITHOUT ROWID;
CREATE INDEX context_view_text_seek ON context_view_text_bounds(view_id,facet,first_ordinal DESC);

CREATE TRIGGER context_view_text_insert AFTER INSERT ON context_view_item_blocks BEGIN
    INSERT INTO context_view_text_bounds
    SELECT NEW.view_id,NEW.block_ordinal,facet,first_ordinal
    FROM context_block_text_bounds WHERE block_id=NEW.block_id;
END;
CREATE TRIGGER context_view_text_update AFTER UPDATE OF block_id ON context_view_item_blocks BEGIN
    DELETE FROM context_view_text_bounds WHERE view_id=OLD.view_id AND block_ordinal=OLD.block_ordinal;
    INSERT INTO context_view_text_bounds
    SELECT NEW.view_id,NEW.block_ordinal,facet,first_ordinal
    FROM context_block_text_bounds WHERE block_id=NEW.block_id;
END;
CREATE TRIGGER context_view_text_delete AFTER DELETE ON context_view_item_blocks BEGIN
    DELETE FROM context_view_text_bounds WHERE view_id=OLD.view_id AND block_ordinal=OLD.block_ordinal;
END;
-- 最终标记在 terminal convergence 写入；其成员可能已在上次 commit 可见。
CREATE TRIGGER context_view_text_final AFTER UPDATE OF phase ON item_projections
WHEN NEW.phase='final_answer' AND OLD.phase IS NOT NEW.phase BEGIN
    INSERT INTO context_block_text_bounds
    SELECT block_id,facet,logical_item_ordinal FROM context_text_members
    WHERE item_id=NEW.item_id AND facet='previous_reply'
    ON CONFLICT(block_id,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
    INSERT INTO context_view_text_bounds
    SELECT refs.view_id,refs.block_ordinal,member.facet,member.logical_item_ordinal
    FROM context_text_members member CROSS JOIN context_view_item_blocks refs USING(block_id)
    WHERE member.item_id=NEW.item_id AND member.facet='previous_reply'
    ON CONFLICT(view_id,block_ordinal,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
END;

