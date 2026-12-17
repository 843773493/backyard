-- canonical Item 只在 catalog 持有身份。历史预览按原整数定位单独存储。
DROP TRIGGER context_block_text_insert;
DROP TRIGGER context_view_text_final;
DROP VIEW context_text_members;
ALTER TABLE item_projections RENAME TO rollout_previous_item_projections;

CREATE TABLE item_projections (
    item_sequence INTEGER PRIMARY KEY REFERENCES item_catalog(item_sequence) ON DELETE CASCADE,
    content BLOB NOT NULL,
    content_length INTEGER NOT NULL CHECK(content_length>=0),
    content_truncated INTEGER NOT NULL CHECK(content_truncated IN (0,1)),
    is_refusal INTEGER NOT NULL CHECK(is_refusal IN (0,1)),
    phase TEXT,
    updated_at TEXT NOT NULL
);
INSERT INTO item_projections
SELECT item_sequence,content,content_length,content_truncated,substr(content,1,4)='[拒绝]',phase,updated_at
FROM rollout_previous_item_projections;
DROP TABLE rollout_previous_item_projections;

CREATE VIEW context_text_members AS
SELECT member.block_id,member.item_id,member.logical_item_ordinal,
    CASE projection.phase WHEN 'user_input' THEN 'question'
        WHEN 'summary' THEN 'summary' ELSE 'previous_reply' END AS facet
FROM context_membership_items member
CROSS JOIN item_catalog item USING(item_id)
CROSS JOIN item_projections projection USING(item_sequence)
WHERE member.visible=1 AND item.status='completed'
    AND (projection.phase='user_input'
         OR (projection.phase='final_answer' AND projection.is_refusal=0)
         OR (projection.phase='summary' AND member.context_selected=1))
    AND projection.content_length>0;

CREATE TRIGGER context_block_text_insert AFTER INSERT ON context_membership_items BEGIN
    INSERT INTO context_block_text_bounds
    SELECT NEW.block_id,facet,NEW.logical_item_ordinal FROM context_text_members
    WHERE block_id=NEW.block_id AND logical_item_ordinal=NEW.logical_item_ordinal
    ON CONFLICT(block_id,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
END;

CREATE TRIGGER context_view_text_final AFTER UPDATE OF phase ON item_projections
WHEN NEW.phase='final_answer' AND OLD.phase IS NOT NEW.phase BEGIN
    INSERT INTO context_block_text_bounds
    SELECT block_id,facet,logical_item_ordinal FROM context_text_members
    WHERE item_id=(SELECT item_id FROM item_catalog WHERE item_sequence=NEW.item_sequence)
      AND facet='previous_reply'
    ON CONFLICT(block_id,facet) DO UPDATE SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
    INSERT INTO context_view_text_locations
    SELECT refs.view_sequence,refs.block_ordinal,member.facet,member.logical_item_ordinal
    FROM context_text_members member CROSS JOIN context_view_blocks refs USING(block_id)
    WHERE member.item_id=(SELECT item_id FROM item_catalog WHERE item_sequence=NEW.item_sequence)
      AND member.facet='previous_reply'
    ON CONFLICT(view_sequence,block_ordinal,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
END;
