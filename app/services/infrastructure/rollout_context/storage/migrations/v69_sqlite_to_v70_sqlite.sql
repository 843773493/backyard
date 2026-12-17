-- 同一有序成员块集只存一次。可变的 active view 修改时由原写入方取得独占块集。
DROP TRIGGER context_view_blocks_insert;
DROP TRIGGER context_view_blocks_update;
DROP TRIGGER context_view_blocks_delete;
DROP TRIGGER context_view_text_insert;
DROP TRIGGER context_view_text_update;
DROP TRIGGER context_view_text_final;
DROP VIEW context_view_items;
DROP VIEW context_view_item_blocks;
DROP INDEX view_item_blocks_source;
DROP INDEX view_block_context_cutoff;
DROP INDEX context_view_question_seek;
DROP INDEX context_view_summary_seek;
DROP INDEX context_view_previous_reply_seek;
ALTER TABLE context_view_blocks RENAME TO rollout_old_view_blocks;

CREATE TABLE context_block_sets (set_sequence INTEGER PRIMARY KEY);
ALTER TABLE context_views ADD COLUMN block_set_sequence INTEGER REFERENCES context_block_sets(set_sequence);
CREATE INDEX context_views_block_sets ON context_views(block_set_sequence) WHERE block_set_sequence IS NOT NULL;

CREATE TABLE context_view_blocks (
    set_sequence INTEGER NOT NULL REFERENCES context_block_sets(set_sequence) ON DELETE CASCADE,
    block_ordinal INTEGER NOT NULL,
    block_id INTEGER NOT NULL REFERENCES context_membership_blocks(block_id),
    rewind_root_headers_json TEXT,
    rewind_root_headers_control_sequence INTEGER,
    first_context_ordinal INTEGER,
    question_ordinal INTEGER,
    summary_ordinal INTEGER,
    previous_reply_ordinal INTEGER,
    PRIMARY KEY(set_sequence,block_ordinal)
) WITHOUT ROWID;

-- 消息检查点独占其 Replay 边界。展示视图的等价块序列共享本库坐标。
CREATE TEMP TABLE rollout_block_set_groups AS
SELECT view_sequence, MIN(view_sequence) OVER (PARTITION BY identified) AS set_sequence
FROM (
    SELECT refs.view_sequence,
           CASE WHEN view.view_kind='checkpoint_messages' THEN refs.view_sequence ELSE
                json_group_array(json_array(block_ordinal,block_id,rewind_root_headers_json,
                    rewind_root_headers_control_sequence) ORDER BY block_ordinal) END AS identified
    FROM rollout_old_view_blocks refs
    CROSS JOIN context_views view ON view.creation_sequence=refs.view_sequence
    GROUP BY refs.view_sequence
);
INSERT INTO context_block_sets SELECT set_sequence FROM rollout_block_set_groups WHERE view_sequence=set_sequence;
UPDATE context_views SET block_set_sequence=chosen.set_sequence
FROM rollout_block_set_groups chosen WHERE context_views.creation_sequence=chosen.view_sequence;
INSERT INTO context_view_blocks
SELECT old.* FROM rollout_block_set_groups chosen
CROSS JOIN rollout_old_view_blocks old ON old.view_sequence=chosen.set_sequence
WHERE chosen.view_sequence=chosen.set_sequence;
DROP TABLE rollout_block_set_groups;
DROP TABLE rollout_old_view_blocks;

CREATE INDEX view_item_blocks_source ON context_view_blocks(block_id,set_sequence);
CREATE INDEX view_block_context_cutoff ON context_view_blocks(set_sequence,first_context_ordinal,block_id)
WHERE first_context_ordinal IS NOT NULL;
CREATE INDEX context_view_question_seek ON context_view_blocks(set_sequence,question_ordinal)
WHERE question_ordinal IS NOT NULL;
CREATE INDEX context_view_summary_seek ON context_view_blocks(set_sequence,summary_ordinal)
WHERE summary_ordinal IS NOT NULL;
CREATE INDEX context_view_previous_reply_seek ON context_view_blocks(set_sequence,previous_reply_ordinal)
WHERE previous_reply_ordinal IS NOT NULL;

CREATE VIEW context_view_item_blocks AS
SELECT view.view_id,ref.block_ordinal,ref.block_id,ref.rewind_root_headers_json,
       ref.rewind_root_headers_control_sequence,ref.first_context_ordinal
FROM context_views view JOIN context_view_blocks ref ON ref.set_sequence=view.block_set_sequence;

CREATE VIEW context_view_items AS
SELECT refs.view_id, member.item_id, member.logical_item_ordinal, member.visible,
    member.source_kind, member.context_selected, member.context_ordinal
FROM context_view_item_blocks refs JOIN context_membership_item_ids member USING(block_id);

CREATE TRIGGER context_view_blocks_insert INSTEAD OF INSERT ON context_view_item_blocks BEGIN
    INSERT INTO context_view_blocks(set_sequence,block_ordinal,block_id,rewind_root_headers_json,
                                    rewind_root_headers_control_sequence,first_context_ordinal)
    VALUES ((SELECT block_set_sequence FROM context_views WHERE view_id=NEW.view_id),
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
    WHERE set_sequence=(SELECT block_set_sequence FROM context_views WHERE view_id=OLD.view_id)
        AND block_ordinal=OLD.block_ordinal;
END;

CREATE TRIGGER context_view_blocks_delete INSTEAD OF DELETE ON context_view_item_blocks BEGIN
    DELETE FROM context_view_blocks
    WHERE set_sequence=(SELECT block_set_sequence FROM context_views WHERE view_id=OLD.view_id)
        AND block_ordinal=OLD.block_ordinal;
END;

CREATE TRIGGER context_view_text_insert AFTER INSERT ON context_view_blocks
WHEN EXISTS(SELECT 1 FROM context_block_text_bounds WHERE block_id=NEW.block_id) BEGIN
    UPDATE context_view_blocks
    SET (question_ordinal,summary_ordinal,previous_reply_ordinal)=(
        SELECT MAX(first_ordinal) FILTER (WHERE facet='question'),
               MAX(first_ordinal) FILTER (WHERE facet='summary'),
               MAX(first_ordinal) FILTER (WHERE facet='previous_reply')
        FROM context_block_text_bounds WHERE block_id=NEW.block_id
    )
    WHERE set_sequence=NEW.set_sequence AND block_ordinal=NEW.block_ordinal;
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
    WHERE set_sequence=NEW.set_sequence AND block_ordinal=NEW.block_ordinal;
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

CREATE TRIGGER context_view_block_set_replaced AFTER UPDATE OF block_set_sequence ON context_views
WHEN OLD.block_set_sequence IS NOT NULL AND NEW.block_set_sequence IS NOT OLD.block_set_sequence BEGIN
    DELETE FROM context_block_sets WHERE set_sequence=OLD.block_set_sequence
      AND NOT EXISTS (SELECT 1 FROM context_views WHERE block_set_sequence=OLD.block_set_sequence);
END;
CREATE TRIGGER context_view_block_set_deleted AFTER DELETE ON context_views
WHEN OLD.block_set_sequence IS NOT NULL BEGIN
    DELETE FROM context_block_sets WHERE set_sequence=OLD.block_set_sequence
      AND NOT EXISTS (SELECT 1 FROM context_views WHERE block_set_sequence=OLD.block_set_sequence);
END;
