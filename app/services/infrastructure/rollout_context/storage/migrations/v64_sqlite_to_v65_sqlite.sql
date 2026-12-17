-- 三类正文位置属于同一 view 成员块；把行和级联删除都交回成员块。
DROP TRIGGER context_view_text_insert;
DROP TRIGGER context_view_text_update;
DROP TRIGGER context_view_text_final;

ALTER TABLE context_view_blocks ADD COLUMN question_ordinal INTEGER;
ALTER TABLE context_view_blocks ADD COLUMN summary_ordinal INTEGER;
ALTER TABLE context_view_blocks ADD COLUMN previous_reply_ordinal INTEGER;

UPDATE context_view_blocks
SET (question_ordinal,summary_ordinal,previous_reply_ordinal)=(
    SELECT MAX(first_ordinal) FILTER (WHERE facet='question'),
           MAX(first_ordinal) FILTER (WHERE facet='summary'),
           MAX(first_ordinal) FILTER (WHERE facet='previous_reply')
    FROM context_view_text_locations
    WHERE view_sequence=context_view_blocks.view_sequence AND block_ordinal=context_view_blocks.block_ordinal
);

DROP TABLE context_view_text_locations;

CREATE INDEX context_view_question_seek ON context_view_blocks(view_sequence,question_ordinal)
WHERE question_ordinal IS NOT NULL;
CREATE INDEX context_view_summary_seek ON context_view_blocks(view_sequence,summary_ordinal)
WHERE summary_ordinal IS NOT NULL;
CREATE INDEX context_view_previous_reply_seek ON context_view_blocks(view_sequence,previous_reply_ordinal)
WHERE previous_reply_ordinal IS NOT NULL;

CREATE TRIGGER context_view_text_insert AFTER INSERT ON context_view_blocks
WHEN EXISTS(SELECT 1 FROM context_block_text_bounds WHERE block_id=NEW.block_id) BEGIN
    UPDATE context_view_blocks
    SET (question_ordinal,summary_ordinal,previous_reply_ordinal)=(
        SELECT MAX(first_ordinal) FILTER (WHERE facet='question'),
               MAX(first_ordinal) FILTER (WHERE facet='summary'),
               MAX(first_ordinal) FILTER (WHERE facet='previous_reply')
        FROM context_block_text_bounds WHERE block_id=NEW.block_id
    )
    WHERE view_sequence=NEW.view_sequence AND block_ordinal=NEW.block_ordinal;
END;

CREATE TRIGGER context_view_text_update AFTER UPDATE OF block_id ON context_view_blocks
WHEN NEW.block_id<>OLD.block_id BEGIN
    UPDATE context_view_blocks
    SET (question_ordinal,summary_ordinal,previous_reply_ordinal)=(
        SELECT MAX(first_ordinal) FILTER (WHERE facet='question'),
               MAX(first_ordinal) FILTER (WHERE facet='summary'),
               MAX(first_ordinal) FILTER (WHERE facet='previous_reply')
        FROM context_block_text_bounds WHERE block_id=NEW.block_id
    )
    WHERE view_sequence=NEW.view_sequence AND block_ordinal=NEW.block_ordinal;
END;

-- 答复成为最终项时更新其所属共享块，再更新引用这个块的视图。
CREATE TRIGGER context_view_text_final AFTER UPDATE OF phase ON item_projections
WHEN NEW.phase='final_answer' AND OLD.phase IS NOT NEW.phase BEGIN
    INSERT INTO context_block_text_bounds
    SELECT block_id,facet,logical_item_ordinal FROM context_text_members
    WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
    ON CONFLICT(block_id,facet) DO UPDATE
        SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);

    UPDATE context_view_blocks SET previous_reply_ordinal=(
        SELECT first_ordinal FROM context_block_text_bounds
        WHERE block_id=context_view_blocks.block_id AND facet='previous_reply'
    )
    WHERE block_id IN (
        SELECT block_id FROM context_text_members WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
    );
END;
