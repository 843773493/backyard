-- 历史视图共享相同选集；按逻辑序号分页和按 Turn 点查仍各有一条索引。
DROP VIEW context_view_turns;
ALTER TABLE context_view_turn_coordinates RENAME TO rollout_old_turn_coordinates;

CREATE TABLE context_turn_coordinate_sets (
    set_sequence INTEGER PRIMARY KEY,
    content_hash BLOB UNIQUE
);
ALTER TABLE context_views ADD COLUMN turn_set_sequence INTEGER
    REFERENCES context_turn_coordinate_sets(set_sequence);
CREATE INDEX context_views_turn_sets ON context_views(turn_set_sequence)
    WHERE turn_set_sequence IS NOT NULL;

CREATE TABLE context_view_turn_coordinates (
    set_sequence INTEGER NOT NULL REFERENCES context_turn_coordinate_sets(set_sequence) ON DELETE CASCADE,
    turn_ordinal INTEGER NOT NULL REFERENCES turns(turn_ordinal) ON DELETE CASCADE,
    logical_turn_ordinal INTEGER NOT NULL,
    user_message_sequence INTEGER,
    final_message_sequence INTEGER,
    root_item_sequence INTEGER REFERENCES item_catalog(item_sequence) ON DELETE CASCADE
        CHECK(root_item_sequence IS NULL OR root_item_sequence > 0),
    PRIMARY KEY(set_sequence,logical_turn_ordinal),
    UNIQUE(set_sequence,turn_ordinal)
) WITHOUT ROWID;

-- 按全部坐标内容合并旧行，保留每个 view 的稀疏逻辑序号和 NULL。
CREATE TEMP TABLE rollout_turn_coordinate_groups AS
SELECT view_sequence, MIN(view_sequence) OVER (PARTITION BY coordinates) AS set_sequence
FROM (
    SELECT view_sequence,json_group_array(json_array(turn_ordinal,logical_turn_ordinal,
        user_message_sequence,final_message_sequence,root_item_sequence) ORDER BY logical_turn_ordinal) AS coordinates
    FROM rollout_old_turn_coordinates GROUP BY view_sequence
);
INSERT INTO context_turn_coordinate_sets(set_sequence)
SELECT set_sequence FROM rollout_turn_coordinate_groups WHERE view_sequence=set_sequence;
UPDATE context_views SET turn_set_sequence=selected.set_sequence
FROM rollout_turn_coordinate_groups selected WHERE context_views.creation_sequence=selected.view_sequence;
INSERT INTO context_view_turn_coordinates
SELECT old.* FROM rollout_turn_coordinate_groups selected
CROSS JOIN rollout_old_turn_coordinates old ON old.view_sequence=selected.set_sequence
WHERE selected.view_sequence=selected.set_sequence;
DROP TABLE rollout_turn_coordinate_groups;
DROP TABLE rollout_old_turn_coordinates;

CREATE VIEW context_view_turns AS
SELECT view.view_id,turn.turn_id,selected.logical_turn_ordinal,selected.user_message_sequence,
       selected.final_message_sequence,root.item_id AS root_input_item_id
FROM context_views view
JOIN context_view_turn_coordinates selected ON selected.set_sequence=view.turn_set_sequence
JOIN turns turn ON turn.turn_ordinal=selected.turn_ordinal
LEFT JOIN item_catalog root ON root.item_sequence=selected.root_item_sequence;

CREATE TRIGGER context_view_turn_set_replaced AFTER UPDATE OF turn_set_sequence ON context_views
WHEN OLD.turn_set_sequence IS NOT NULL AND NEW.turn_set_sequence IS NOT OLD.turn_set_sequence BEGIN
    DELETE FROM context_turn_coordinate_sets WHERE set_sequence=OLD.turn_set_sequence
      AND NOT EXISTS (SELECT 1 FROM context_views WHERE turn_set_sequence=OLD.turn_set_sequence);
END;
CREATE TRIGGER context_view_turn_set_deleted AFTER DELETE ON context_views
WHEN OLD.turn_set_sequence IS NOT NULL BEGIN
    DELETE FROM context_turn_coordinate_sets WHERE set_sequence=OLD.turn_set_sequence
      AND NOT EXISTS (SELECT 1 FROM context_views WHERE turn_set_sequence=OLD.turn_set_sequence);
END;
-- Fork 裁掉全局 Turn 或 Item 时，级联删除也会改变选集内容。
CREATE TRIGGER context_turn_coordinate_removed AFTER DELETE ON context_view_turn_coordinates BEGIN
    UPDATE context_turn_coordinate_sets SET content_hash=NULL
    WHERE set_sequence=OLD.set_sequence AND content_hash IS NOT NULL;
END;
