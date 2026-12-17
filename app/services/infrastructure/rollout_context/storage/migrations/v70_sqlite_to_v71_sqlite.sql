-- 冻结视图复用相同坐标页，追加 Turn 只改变末页。以逻辑序号分段，
-- 保留稀疏坐标和旧版本的最终消息指针。
DROP VIEW context_view_turns;
DROP TRIGGER context_turn_coordinate_removed;
ALTER TABLE context_view_turn_coordinates RENAME TO rollout_old_turn_coordinates;

CREATE TABLE context_turn_coordinate_pages (
    page_id INTEGER PRIMARY KEY,
    content_key TEXT UNIQUE
);

CREATE TABLE context_turn_set_pages (
    set_sequence INTEGER NOT NULL REFERENCES context_turn_coordinate_sets(set_sequence) ON DELETE CASCADE,
    page_ordinal INTEGER NOT NULL,
    page_id INTEGER NOT NULL REFERENCES context_turn_coordinate_pages(page_id),
    PRIMARY KEY(set_sequence,page_ordinal)
) WITHOUT ROWID;
CREATE INDEX turn_set_pages_identity ON context_turn_set_pages(page_id,set_sequence);

CREATE TABLE context_turn_page_coordinates (
    page_id INTEGER NOT NULL REFERENCES context_turn_coordinate_pages(page_id) ON DELETE CASCADE,
    turn_ordinal INTEGER NOT NULL REFERENCES turns(turn_ordinal) ON DELETE CASCADE,
    logical_turn_ordinal INTEGER NOT NULL,
    user_message_sequence INTEGER,
    final_message_sequence INTEGER,
    root_item_sequence INTEGER REFERENCES item_catalog(item_sequence) ON DELETE CASCADE
        CHECK(root_item_sequence IS NULL OR root_item_sequence > 0),
    PRIMARY KEY(page_id,logical_turn_ordinal),
    UNIQUE(page_id,turn_ordinal)
) WITHOUT ROWID;
CREATE INDEX turn_page_coordinates_identity ON context_turn_page_coordinates(turn_ordinal,page_id);

CREATE TEMP TABLE rollout_turn_pages AS
SELECT set_sequence,(logical_turn_ordinal-1)/16 AS page_ordinal,
       json_group_array(json_array(turn_ordinal,logical_turn_ordinal,user_message_sequence,
           final_message_sequence,root_item_sequence) ORDER BY logical_turn_ordinal) AS content_key
FROM rollout_old_turn_coordinates GROUP BY set_sequence,page_ordinal;
INSERT INTO context_turn_coordinate_pages(content_key)
SELECT DISTINCT content_key FROM rollout_turn_pages;
INSERT INTO context_turn_set_pages
SELECT selected.set_sequence,selected.page_ordinal,page.page_id
FROM rollout_turn_pages selected JOIN context_turn_coordinate_pages page USING(content_key);
INSERT INTO context_turn_page_coordinates
SELECT page.page_id,entry.value->>0,entry.value->>1,entry.value->>2,entry.value->>3,entry.value->>4
FROM context_turn_coordinate_pages page CROSS JOIN json_each(page.content_key) entry;
DROP TABLE rollout_turn_pages;
DROP TABLE rollout_old_turn_coordinates;

CREATE VIEW context_view_turn_coordinates AS
SELECT pages.set_sequence,pages.page_ordinal,coordinate.*
FROM context_turn_set_pages pages
JOIN context_turn_page_coordinates coordinate USING(page_id);

CREATE VIEW context_view_turns AS
SELECT view.view_id,turn.turn_id,selected.logical_turn_ordinal,selected.user_message_sequence,
       selected.final_message_sequence,root.item_id AS root_input_item_id,selected.page_ordinal
FROM context_views view
JOIN context_view_turn_coordinates selected ON selected.set_sequence=view.turn_set_sequence
JOIN turns turn ON turn.turn_ordinal=selected.turn_ordinal
LEFT JOIN item_catalog root ON root.item_sequence=selected.root_item_sequence;

CREATE TRIGGER context_turn_page_replaced AFTER UPDATE OF page_id ON context_turn_set_pages
WHEN OLD.page_id<>NEW.page_id BEGIN
    DELETE FROM context_turn_coordinate_pages WHERE page_id=OLD.page_id
      AND NOT EXISTS (SELECT 1 FROM context_turn_set_pages WHERE page_id=OLD.page_id);
END;
CREATE TRIGGER context_turn_page_removed AFTER DELETE ON context_turn_set_pages BEGIN
    DELETE FROM context_turn_coordinate_pages WHERE page_id=OLD.page_id
      AND NOT EXISTS (SELECT 1 FROM context_turn_set_pages WHERE page_id=OLD.page_id);
END;
-- Fork 的私有候选裁掉正文时，不能再按原内容复用受影响的页或选集。
CREATE TRIGGER context_turn_page_coordinate_removed AFTER DELETE ON context_turn_page_coordinates BEGIN
    UPDATE context_turn_coordinate_pages SET content_key=NULL WHERE page_id=OLD.page_id AND content_key IS NOT NULL;
    UPDATE context_turn_coordinate_sets SET content_hash=NULL WHERE content_hash IS NOT NULL
      AND set_sequence IN (SELECT set_sequence FROM context_turn_set_pages WHERE page_id=OLD.page_id);
END;

-- 旧输入可在创建下一份 checkpoint 前单独提交，按其来源分支直接 seek 第一份 header。
DROP INDEX IF EXISTS checkpoint_branch_namespace;
CREATE INDEX checkpoint_branch_namespace ON checkpoints(branch_id,checkpoint_ns,commit_id);
