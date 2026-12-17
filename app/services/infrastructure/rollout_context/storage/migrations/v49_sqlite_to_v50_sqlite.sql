DROP TRIGGER view_block_bounds_insert;
DROP TRIGGER view_block_bounds_update;
DROP TRIGGER context_view_text_insert;
DROP TRIGGER context_view_text_update;
DROP TRIGGER context_view_text_delete;
DROP TRIGGER context_view_text_final;
DROP VIEW context_view_items;
ALTER TABLE context_view_item_blocks RENAME TO rollout_old_view_blocks;
ALTER TABLE context_view_text_bounds RENAME TO rollout_old_view_text;
DROP INDEX view_item_blocks_source;
DROP INDEX view_block_context_cutoff;
DROP INDEX context_view_text_seek;

CREATE TABLE context_view_blocks (
    view_sequence INTEGER NOT NULL REFERENCES context_views(creation_sequence),
    block_ordinal INTEGER NOT NULL,
    block_id INTEGER NOT NULL REFERENCES context_membership_blocks(block_id),
    rewind_root_headers_json TEXT,
    rewind_root_headers_control_sequence INTEGER,
    first_context_ordinal INTEGER,
    PRIMARY KEY(view_sequence,block_ordinal)
) WITHOUT ROWID;
INSERT INTO context_view_blocks
SELECT (SELECT view.creation_sequence FROM context_views view WHERE view.view_id=old.view_id),
       old.block_ordinal,old.block_id,old.rewind_root_headers_json,
       old.rewind_root_headers_control_sequence,old.first_context_ordinal
FROM rollout_old_view_blocks old;
DROP TABLE rollout_old_view_blocks;
CREATE INDEX view_item_blocks_source ON context_view_blocks(block_id,view_sequence);
CREATE INDEX view_block_context_cutoff
ON context_view_blocks(view_sequence,first_context_ordinal,block_id)
WHERE first_context_ordinal IS NOT NULL;

CREATE TABLE context_view_text_locations (
    view_sequence INTEGER NOT NULL,
    block_ordinal INTEGER NOT NULL,
    facet TEXT NOT NULL,
    first_ordinal INTEGER NOT NULL,
    PRIMARY KEY(view_sequence,block_ordinal,facet),
    FOREIGN KEY(view_sequence,block_ordinal)
        REFERENCES context_view_blocks(view_sequence,block_ordinal) ON DELETE CASCADE
) WITHOUT ROWID;
INSERT INTO context_view_text_locations
SELECT (SELECT view.creation_sequence FROM context_views view WHERE view.view_id=old.view_id),
       old.block_ordinal,old.facet,old.first_ordinal
FROM rollout_old_view_text old;
DROP TABLE rollout_old_view_text;
CREATE INDEX context_view_text_seek ON context_view_text_locations(view_sequence,facet,first_ordinal DESC);

-- 业务查询以稳定 view ID 定位，关联表使用本库内的不可变顺序。
CREATE VIEW context_view_item_blocks AS
SELECT view.view_id,ref.block_ordinal,ref.block_id,ref.rewind_root_headers_json,
       ref.rewind_root_headers_control_sequence,ref.first_context_ordinal
FROM context_views view JOIN context_view_blocks ref ON ref.view_sequence=view.creation_sequence;

CREATE VIEW context_view_items AS
SELECT refs.view_id, member.item_id, member.logical_item_ordinal, member.visible,
    member.source_kind, member.context_selected, member.context_ordinal
FROM context_view_item_blocks refs JOIN context_membership_items member ON member.block_id=refs.block_id;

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

CREATE TRIGGER context_view_blocks_delete INSTEAD OF DELETE ON context_view_item_blocks BEGIN
    DELETE FROM context_view_blocks
    WHERE view_sequence=(SELECT creation_sequence FROM context_views WHERE view_id=OLD.view_id)
        AND block_ordinal=OLD.block_ordinal;
END;

CREATE TRIGGER context_view_text_insert AFTER INSERT ON context_view_blocks BEGIN
    INSERT INTO context_view_text_locations
    SELECT NEW.view_sequence,NEW.block_ordinal,facet,first_ordinal
    FROM context_block_text_bounds WHERE block_id=NEW.block_id;
END;
CREATE TRIGGER context_view_text_update AFTER UPDATE OF block_id ON context_view_blocks
WHEN NEW.block_id<>OLD.block_id BEGIN
    DELETE FROM context_view_text_locations
    WHERE view_sequence=OLD.view_sequence AND block_ordinal=OLD.block_ordinal;
    INSERT INTO context_view_text_locations
    SELECT NEW.view_sequence,NEW.block_ordinal,facet,first_ordinal
    FROM context_block_text_bounds WHERE block_id=NEW.block_id;
END;
-- 最终标记在 terminal convergence 写入；其成员可能已在上次 commit 可见。
CREATE TRIGGER context_view_text_final AFTER UPDATE OF phase ON item_projections
WHEN NEW.phase='final_answer' AND OLD.phase IS NOT NEW.phase BEGIN
    INSERT INTO context_block_text_bounds
    SELECT block_id,facet,logical_item_ordinal FROM context_text_members
    WHERE item_id=NEW.item_id AND facet='previous_reply'
    ON CONFLICT(block_id,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
    INSERT INTO context_view_text_locations
    SELECT refs.view_sequence,refs.block_ordinal,member.facet,member.logical_item_ordinal
    FROM context_text_members member CROSS JOIN context_view_blocks refs USING(block_id)
    WHERE member.item_id=NEW.item_id AND member.facet='previous_reply'
    ON CONFLICT(view_sequence,block_ordinal,facet) DO UPDATE
       SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);
END;

-- ancestor_depth 由 jump_level 决定，只保存跳转落点。
ALTER TABLE context_view_jumps RENAME TO rollout_old_view_jumps;
CREATE TABLE context_view_jumps (
    view_sequence INTEGER NOT NULL REFERENCES context_views(creation_sequence),
    jump_level INTEGER NOT NULL,
    ancestor_sequence INTEGER NOT NULL REFERENCES context_views(creation_sequence),
    PRIMARY KEY(view_sequence,jump_level)
) WITHOUT ROWID;
INSERT INTO context_view_jumps
SELECT (SELECT creation_sequence FROM context_views WHERE view_id=old.view_id), old.jump_level,
       CASE WHEN old.jump_level BETWEEN 0 AND 62 AND old.ancestor_depth=(1 << old.jump_level)
            THEN (SELECT creation_sequence FROM context_views WHERE view_id=old.ancestor_view_id)
       END
FROM rollout_old_view_jumps old;
DROP TABLE rollout_old_view_jumps;

-- 保留两条有界读取路径：按 view 页游标顺序读，或在 view 内按 Turn 定点查。
ALTER TABLE context_view_turns RENAME TO rollout_old_view_turns;
CREATE TABLE context_view_turn_coordinates (
    view_sequence INTEGER NOT NULL REFERENCES context_views(creation_sequence) ON DELETE CASCADE,
    turn_ordinal INTEGER NOT NULL REFERENCES turns(turn_ordinal) ON DELETE CASCADE,
    logical_turn_ordinal INTEGER NOT NULL,
    user_message_sequence INTEGER,
    final_message_sequence INTEGER,
    root_item_sequence INTEGER REFERENCES item_catalog(item_sequence) ON DELETE CASCADE
        CHECK(root_item_sequence IS NULL OR root_item_sequence > 0),
    PRIMARY KEY(view_sequence,logical_turn_ordinal),
    UNIQUE(view_sequence,turn_ordinal)
) WITHOUT ROWID;

INSERT INTO context_view_turn_coordinates
SELECT view.creation_sequence,turn.turn_ordinal,old.logical_turn_ordinal,
       old.user_message_sequence,old.final_message_sequence,
       CASE WHEN old.root_input_item_id IS NOT NULL THEN COALESCE(root.item_sequence,-1) END
FROM rollout_old_view_turns old
LEFT JOIN context_views view USING(view_id)
LEFT JOIN turns turn USING(turn_id)
LEFT JOIN item_catalog root ON root.item_id=old.root_input_item_id;
DROP TABLE rollout_old_view_turns;

CREATE VIEW context_view_turns AS
SELECT view.view_id,turn.turn_id,selected.logical_turn_ordinal,selected.user_message_sequence,
       selected.final_message_sequence,root.item_id AS root_input_item_id
FROM context_views view
JOIN context_view_turn_coordinates selected ON selected.view_sequence=view.creation_sequence
JOIN turns turn ON turn.turn_ordinal=selected.turn_ordinal
LEFT JOIN item_catalog root ON root.item_sequence=selected.root_item_sequence;

CREATE TRIGGER context_view_turns_insert INSTEAD OF INSERT ON context_view_turns BEGIN
    INSERT INTO context_view_turn_coordinates
    VALUES ((SELECT creation_sequence FROM context_views WHERE view_id=NEW.view_id),
            (SELECT turn_ordinal FROM turns WHERE turn_id=NEW.turn_id),NEW.logical_turn_ordinal,
            NEW.user_message_sequence,NEW.final_message_sequence,
            CASE WHEN NEW.root_input_item_id IS NOT NULL
                THEN COALESCE((SELECT item_sequence FROM item_catalog WHERE item_id=NEW.root_input_item_id),-1)
            END);
END;
CREATE TRIGGER context_view_turns_update INSTEAD OF UPDATE ON context_view_turns BEGIN
    UPDATE context_view_turn_coordinates SET logical_turn_ordinal=NEW.logical_turn_ordinal,
        user_message_sequence=NEW.user_message_sequence,final_message_sequence=NEW.final_message_sequence,
        root_item_sequence=CASE WHEN NEW.root_input_item_id IS NOT NULL
            THEN COALESCE((SELECT item_sequence FROM item_catalog WHERE item_id=NEW.root_input_item_id),-1)
        END
    WHERE view_sequence=(SELECT creation_sequence FROM context_views WHERE view_id=OLD.view_id)
      AND logical_turn_ordinal=OLD.logical_turn_ordinal;
END;
CREATE TRIGGER context_view_turns_delete INSTEAD OF DELETE ON context_view_turns BEGIN
    DELETE FROM context_view_turn_coordinates
    WHERE view_sequence=(SELECT creation_sequence FROM context_views WHERE view_id=OLD.view_id)
      AND logical_turn_ordinal=OLD.logical_turn_ordinal;
END;
