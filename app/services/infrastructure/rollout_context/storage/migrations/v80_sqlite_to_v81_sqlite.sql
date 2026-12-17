-- 每个视图共享一个有序页目录的冻结前缀，并单独拥有可变化的末页。
DROP TRIGGER context_block_page_replaced;
DROP TRIGGER context_block_page_removed;
DROP TRIGGER context_view_text_final;
DROP VIEW context_view_items;
DROP VIEW context_view_item_blocks;
DROP VIEW context_view_blocks;
ALTER TABLE context_block_set_pages RENAME TO rollout_v80_block_set_pages;

CREATE TABLE context_block_directories (directory_id INTEGER PRIMARY KEY);
ALTER TABLE context_block_sets ADD COLUMN directory_id INTEGER REFERENCES context_block_directories(directory_id);
ALTER TABLE context_block_sets ADD COLUMN prefix_end INTEGER NOT NULL DEFAULT 0 CHECK(prefix_end>=0);
CREATE INDEX block_directory_users ON context_block_sets(directory_id,prefix_end) WHERE directory_id IS NOT NULL;

CREATE TABLE context_block_page_refs (
    ref_id INTEGER PRIMARY KEY,
    directory_id INTEGER REFERENCES context_block_directories(directory_id) ON DELETE CASCADE,
    owner_set INTEGER REFERENCES context_block_sets(set_sequence) ON DELETE CASCADE,
    page_ordinal INTEGER NOT NULL,
    page_id INTEGER NOT NULL REFERENCES context_block_pages(page_id),
    first_context_ordinal INTEGER,
    question_ordinal INTEGER,
    summary_ordinal INTEGER,
    previous_reply_ordinal INTEGER,
    CHECK((directory_id IS NULL)<>(owner_set IS NULL))
);
CREATE UNIQUE INDEX block_directory_page_slot ON context_block_page_refs(directory_id,page_ordinal)
WHERE directory_id IS NOT NULL;
CREATE UNIQUE INDEX block_set_tail_slot ON context_block_page_refs(owner_set) WHERE owner_set IS NOT NULL;
CREATE INDEX block_directory_page_source ON context_block_page_refs(page_id,directory_id,owner_set);
CREATE INDEX block_directory_context_cutoff ON context_block_page_refs(directory_id,first_context_ordinal,page_ordinal)
WHERE first_context_ordinal IS NOT NULL AND directory_id IS NOT NULL;
CREATE INDEX block_directory_question_seek ON context_block_page_refs(directory_id,question_ordinal,page_ordinal)
WHERE question_ordinal IS NOT NULL AND directory_id IS NOT NULL;
CREATE INDEX block_directory_summary_seek ON context_block_page_refs(directory_id,summary_ordinal,page_ordinal)
WHERE summary_ordinal IS NOT NULL AND directory_id IS NOT NULL;
CREATE INDEX block_directory_previous_reply_seek ON context_block_page_refs(directory_id,previous_reply_ordinal,page_ordinal)
WHERE previous_reply_ordinal IS NOT NULL AND directory_id IS NOT NULL;

CREATE TEMP TABLE rollout_v80_block_tails AS
SELECT set_sequence,MAX(page_ordinal) AS page_ordinal,COUNT(*)>1 AS has_prefix
FROM rollout_v80_block_set_pages GROUP BY set_sequence;
CREATE UNIQUE INDEX rollout_v80_block_tail_identity ON rollout_v80_block_tails(set_sequence);
INSERT INTO context_block_directories SELECT set_sequence FROM rollout_v80_block_tails WHERE has_prefix;
UPDATE context_block_sets AS sets SET directory_id=sets.set_sequence,prefix_end=tail.page_ordinal
FROM rollout_v80_block_tails tail WHERE tail.set_sequence=sets.set_sequence AND tail.has_prefix;
INSERT INTO context_block_page_refs
    (directory_id,page_ordinal,page_id,first_context_ordinal,question_ordinal,summary_ordinal,previous_reply_ordinal)
SELECT pages.* FROM rollout_v80_block_set_pages pages JOIN rollout_v80_block_tails tail USING(set_sequence)
WHERE pages.page_ordinal<tail.page_ordinal;
INSERT INTO context_block_page_refs
    (owner_set,page_ordinal,page_id,first_context_ordinal,question_ordinal,summary_ordinal,previous_reply_ordinal)
SELECT pages.* FROM rollout_v80_block_set_pages pages JOIN rollout_v80_block_tails tail USING(set_sequence,page_ordinal);
DROP TABLE rollout_v80_block_tails;
DROP TABLE rollout_v80_block_set_pages;

CREATE VIEW context_block_set_pages AS
SELECT sets.set_sequence,page.page_ordinal,page.page_id,page.first_context_ordinal,
       page.question_ordinal,page.summary_ordinal,page.previous_reply_ordinal
FROM context_block_sets sets JOIN context_block_page_refs page
    ON page.owner_set=sets.set_sequence OR (page.directory_id=sets.directory_id AND page.page_ordinal<sets.prefix_end);

CREATE VIEW context_view_blocks AS
SELECT pages.set_sequence,entry.block_ordinal,entry.block_id,entry.rewind_root_headers_json,
       entry.rewind_root_headers_control_sequence,entry.first_context_ordinal,
       entry.question_ordinal,entry.summary_ordinal,entry.previous_reply_ordinal,pages.page_ordinal
FROM context_block_set_pages pages JOIN context_block_page_entries entry USING(page_id);

CREATE VIEW context_view_item_blocks AS
SELECT view.view_id,ref.block_ordinal,ref.block_id,ref.rewind_root_headers_json,
       ref.rewind_root_headers_control_sequence,ref.first_context_ordinal,ref.page_ordinal
FROM context_views view JOIN context_view_blocks ref ON ref.set_sequence=view.block_set_sequence;

CREATE VIEW context_view_items AS
SELECT refs.view_id,member.item_id,member.logical_item_ordinal,member.visible,
       member.source_kind,member.context_selected,member.context_ordinal
FROM context_view_item_blocks refs JOIN context_membership_item_ids member USING(block_id);

-- 释放最后一个引用时清理末页及前缀中不再被任何视图覆盖的尾部。
CREATE TRIGGER context_block_directory_replaced AFTER UPDATE OF directory_id ON context_block_sets
WHEN OLD.directory_id IS NOT NEW.directory_id AND OLD.directory_id IS NOT NULL BEGIN
    DELETE FROM context_block_page_refs WHERE directory_id=OLD.directory_id AND page_ordinal>=COALESCE(
        (SELECT MAX(prefix_end) FROM context_block_sets WHERE directory_id=OLD.directory_id),0);
    DELETE FROM context_block_directories WHERE directory_id=OLD.directory_id
        AND NOT EXISTS (SELECT 1 FROM context_block_sets WHERE directory_id=OLD.directory_id);
END;

CREATE TRIGGER context_block_directory_removed AFTER DELETE ON context_block_sets
WHEN OLD.directory_id IS NOT NULL BEGIN
    DELETE FROM context_block_page_refs WHERE directory_id=OLD.directory_id AND page_ordinal>=COALESCE(
        (SELECT MAX(prefix_end) FROM context_block_sets WHERE directory_id=OLD.directory_id),0);
    DELETE FROM context_block_directories WHERE directory_id=OLD.directory_id
        AND NOT EXISTS (SELECT 1 FROM context_block_sets WHERE directory_id=OLD.directory_id);
END;

CREATE TRIGGER context_block_page_replaced AFTER UPDATE OF page_id ON context_block_page_refs
WHEN OLD.page_id<>NEW.page_id BEGIN
    DELETE FROM context_block_pages WHERE page_id=OLD.page_id
      AND NOT EXISTS (SELECT 1 FROM context_block_page_refs WHERE page_id=OLD.page_id);
END;
CREATE TRIGGER context_block_page_removed AFTER DELETE ON context_block_page_refs BEGIN
    DELETE FROM context_block_pages WHERE page_id=OLD.page_id
      AND NOT EXISTS (SELECT 1 FROM context_block_page_refs WHERE page_id=OLD.page_id);
END;

CREATE TRIGGER context_view_text_final AFTER UPDATE OF phase ON item_projections
WHEN NEW.phase='final_answer' AND OLD.phase IS NOT NEW.phase BEGIN
    INSERT INTO context_block_text_bounds
    SELECT block_id,facet,logical_item_ordinal FROM context_text_members
    WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
    ON CONFLICT(block_id,facet) DO UPDATE SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);

    UPDATE context_block_page_entries SET previous_reply_ordinal=(
        SELECT first_ordinal FROM context_block_text_bounds
        WHERE block_id=context_block_page_entries.block_id AND facet='previous_reply'
    )
    WHERE block_id IN (
        SELECT block_id FROM context_text_members WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
    );

    UPDATE context_block_page_refs SET previous_reply_ordinal=(
        SELECT MIN(previous_reply_ordinal) FROM context_block_page_entries
        WHERE page_id=context_block_page_refs.page_id
    )
    WHERE page_id IN (
        SELECT page_id FROM context_block_page_entries WHERE block_id IN (
            SELECT block_id FROM context_text_members WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
        )
    );
END;
