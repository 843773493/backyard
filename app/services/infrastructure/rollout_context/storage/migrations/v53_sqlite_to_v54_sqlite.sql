-- 成员索引只存本库的不可变 Item 序号，身份继续归 canonical catalog。
DROP TRIGGER context_block_text_insert;
DROP TRIGGER context_view_text_final;
DROP TRIGGER context_view_blocks_insert;
DROP TRIGGER context_view_blocks_update;
DROP VIEW context_text_members;
DROP VIEW context_view_items;

ALTER TABLE context_membership_items RENAME TO rollout_old_members;
CREATE TABLE context_membership_items (
    block_id INTEGER NOT NULL REFERENCES context_membership_blocks(block_id),
    member_index INTEGER NOT NULL,
    item_sequence INTEGER NOT NULL REFERENCES item_catalog(item_sequence),
    logical_item_ordinal INTEGER NOT NULL,
    visible INTEGER NOT NULL,
    source_kind TEXT NOT NULL,
    context_selected INTEGER NOT NULL CHECK(context_selected IN (0,1)),
    context_ordinal INTEGER,
    PRIMARY KEY(block_id,member_index)
) WITHOUT ROWID;
INSERT INTO context_membership_items
SELECT old.block_id,old.member_index,item.item_sequence,old.logical_item_ordinal,old.visible,
       old.source_kind,old.context_selected,old.context_ordinal
FROM rollout_old_members old LEFT JOIN item_catalog item USING(item_id);
DROP TABLE rollout_old_members;
CREATE INDEX membership_items_identity ON context_membership_items(item_sequence,block_id);
CREATE INDEX membership_items_ordinal ON context_membership_items(block_id,logical_item_ordinal);

CREATE VIEW context_membership_item_ids AS
SELECT member.block_id,member.member_index,item.item_id,member.logical_item_ordinal,
       member.visible,member.source_kind,member.context_selected,member.context_ordinal
FROM item_catalog item JOIN context_membership_items member USING(item_sequence);

CREATE VIEW context_view_items AS
SELECT refs.view_id,member.item_id,member.logical_item_ordinal,member.visible,
       member.source_kind,member.context_selected,member.context_ordinal
FROM context_view_item_blocks refs JOIN context_membership_item_ids member USING(block_id);

CREATE TRIGGER context_view_blocks_insert INSTEAD OF INSERT ON context_view_item_blocks BEGIN
    INSERT INTO context_view_blocks(view_sequence,block_ordinal,block_id,rewind_root_headers_json,
                                    rewind_root_headers_control_sequence,first_context_ordinal)
    VALUES ((SELECT creation_sequence FROM context_views WHERE view_id=NEW.view_id),
            NEW.block_ordinal,NEW.block_id,NEW.rewind_root_headers_json,NEW.rewind_root_headers_control_sequence,
            (SELECT MIN(context_ordinal) FROM context_membership_items
             WHERE block_id=NEW.block_id AND visible=1 AND context_selected=1));
END;

CREATE TRIGGER context_view_blocks_update INSTEAD OF UPDATE ON context_view_item_blocks BEGIN
    UPDATE context_view_blocks SET block_id=NEW.block_id,
        rewind_root_headers_json=NEW.rewind_root_headers_json,
        rewind_root_headers_control_sequence=NEW.rewind_root_headers_control_sequence,
        first_context_ordinal=CASE WHEN NEW.block_id=OLD.block_id THEN OLD.first_context_ordinal ELSE (
            SELECT MIN(context_ordinal) FROM context_membership_items
            WHERE block_id=NEW.block_id AND visible=1 AND context_selected=1) END
    WHERE view_sequence=(SELECT creation_sequence FROM context_views WHERE view_id=OLD.view_id)
        AND block_ordinal=OLD.block_ordinal;
END;

CREATE VIEW context_text_members AS
SELECT member.block_id,member.item_sequence,member.logical_item_ordinal,
    CASE projection.phase WHEN 'user_input' THEN 'question'
        WHEN 'summary' THEN 'summary' ELSE 'previous_reply' END AS facet
FROM context_membership_items member
CROSS JOIN item_catalog item ON item.item_sequence=member.item_sequence
CROSS JOIN item_projections projection ON projection.item_sequence=member.item_sequence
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
    WHERE item_sequence=NEW.item_sequence
      AND facet='previous_reply'
    ON CONFLICT(block_id,facet) DO UPDATE SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
    INSERT INTO context_view_text_locations
    SELECT refs.view_sequence,refs.block_ordinal,member.facet,member.logical_item_ordinal
    FROM context_text_members member CROSS JOIN context_view_blocks refs USING(block_id)
    WHERE member.item_sequence=NEW.item_sequence
      AND member.facet='previous_reply'
    ON CONFLICT(view_sequence,block_ordinal,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
END;
