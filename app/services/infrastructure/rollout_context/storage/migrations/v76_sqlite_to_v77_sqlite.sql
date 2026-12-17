-- 冻结视图共享有序块页；相同前缀不再逐块复制关联和查找索引。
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

CREATE TABLE context_block_pages (
    page_id INTEGER PRIMARY KEY,
    content_key BLOB NOT NULL UNIQUE
);
CREATE TABLE context_block_page_entries (
    page_id INTEGER NOT NULL REFERENCES context_block_pages(page_id) ON DELETE CASCADE,
    block_ordinal INTEGER NOT NULL,
    block_id INTEGER NOT NULL REFERENCES context_membership_blocks(block_id),
    rewind_root_headers_json TEXT,
    rewind_root_headers_control_sequence INTEGER,
    first_context_ordinal INTEGER,
    question_ordinal INTEGER,
    summary_ordinal INTEGER,
    previous_reply_ordinal INTEGER,
    PRIMARY KEY(page_id,block_ordinal)
) WITHOUT ROWID;
CREATE INDEX block_page_entry_source ON context_block_page_entries(block_id,page_id);

CREATE TABLE context_block_set_pages (
    set_sequence INTEGER NOT NULL REFERENCES context_block_sets(set_sequence) ON DELETE CASCADE,
    page_ordinal INTEGER NOT NULL,
    page_id INTEGER NOT NULL REFERENCES context_block_pages(page_id),
    first_context_ordinal INTEGER,
    question_ordinal INTEGER,
    summary_ordinal INTEGER,
    previous_reply_ordinal INTEGER,
    PRIMARY KEY(set_sequence,page_ordinal)
) WITHOUT ROWID;
CREATE INDEX block_set_page_source ON context_block_set_pages(page_id,set_sequence);
CREATE INDEX view_block_context_cutoff ON context_block_set_pages(set_sequence,first_context_ordinal,page_id)
WHERE first_context_ordinal IS NOT NULL;
CREATE INDEX context_view_question_seek ON context_block_set_pages(set_sequence,question_ordinal)
WHERE question_ordinal IS NOT NULL;
CREATE INDEX context_view_summary_seek ON context_block_set_pages(set_sequence,summary_ordinal)
WHERE summary_ordinal IS NOT NULL;
CREATE INDEX context_view_previous_reply_seek ON context_block_set_pages(set_sequence,previous_reply_ordinal)
WHERE previous_reply_ordinal IS NOT NULL;

CREATE TEMP TABLE rollout_block_pages AS
SELECT set_sequence,block_ordinal/8 AS page_ordinal,
       json_group_array(json_array(block_ordinal,block_id,rewind_root_headers_json,
            rewind_root_headers_control_sequence) ORDER BY block_ordinal) AS content_key,
       MIN(first_context_ordinal) AS first_context_ordinal,MIN(question_ordinal) AS question_ordinal,
       MIN(summary_ordinal) AS summary_ordinal,MIN(previous_reply_ordinal) AS previous_reply_ordinal
FROM rollout_old_view_blocks GROUP BY set_sequence,page_ordinal;

INSERT INTO context_block_pages(content_key)
SELECT DISTINCT content_key FROM rollout_block_pages;

INSERT INTO context_block_page_entries
SELECT page.page_id,json_extract(entry.value,'$[0]'),json_extract(entry.value,'$[1]'),
       json_extract(entry.value,'$[2]'),json_extract(entry.value,'$[3]'),
       (SELECT MIN(context_ordinal) FROM context_membership_items member
        WHERE member.block_id=json_extract(entry.value,'$[1]') AND member.visible=1 AND member.context_selected=1),
       question.first_ordinal,summary.first_ordinal,reply.first_ordinal
FROM context_block_pages page CROSS JOIN json_each(page.content_key) entry
LEFT JOIN context_block_text_bounds question ON question.block_id=json_extract(entry.value,'$[1]') AND question.facet='question'
LEFT JOIN context_block_text_bounds summary ON summary.block_id=json_extract(entry.value,'$[1]') AND summary.facet='summary'
LEFT JOIN context_block_text_bounds reply ON reply.block_id=json_extract(entry.value,'$[1]') AND reply.facet='previous_reply';

INSERT INTO context_block_set_pages
SELECT selected.set_sequence,selected.page_ordinal,page.page_id,selected.first_context_ordinal,
       selected.question_ordinal,selected.summary_ordinal,selected.previous_reply_ordinal
FROM rollout_block_pages selected JOIN context_block_pages page USING(content_key);
DROP TABLE rollout_block_pages;
DROP TABLE rollout_old_view_blocks;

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

CREATE TRIGGER context_block_page_replaced AFTER UPDATE OF page_id ON context_block_set_pages
WHEN OLD.page_id<>NEW.page_id BEGIN
    DELETE FROM context_block_pages WHERE page_id=OLD.page_id
      AND NOT EXISTS (SELECT 1 FROM context_block_set_pages WHERE page_id=OLD.page_id);
END;
CREATE TRIGGER context_block_page_removed AFTER DELETE ON context_block_set_pages BEGIN
    DELETE FROM context_block_pages WHERE page_id=OLD.page_id
      AND NOT EXISTS (SELECT 1 FROM context_block_set_pages WHERE page_id=OLD.page_id);
END;

CREATE TRIGGER context_view_text_final AFTER UPDATE OF phase ON item_projections
WHEN NEW.phase='final_answer' AND OLD.phase IS NOT NEW.phase BEGIN
    INSERT INTO context_block_text_bounds
    SELECT block_id,facet,logical_item_ordinal FROM context_text_members
    WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
    ON CONFLICT(block_id,facet) DO UPDATE
        SET first_ordinal=MIN(first_ordinal,excluded.first_ordinal);

    UPDATE context_block_page_entries SET previous_reply_ordinal=(
        SELECT first_ordinal FROM context_block_text_bounds
        WHERE block_id=context_block_page_entries.block_id AND facet='previous_reply'
    )
    WHERE block_id IN (
        SELECT block_id FROM context_text_members WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
    );

    UPDATE context_block_set_pages SET previous_reply_ordinal=(
        SELECT MIN(previous_reply_ordinal) FROM context_block_page_entries
        WHERE page_id=context_block_set_pages.page_id
    )
    WHERE page_id IN (
        SELECT page_id FROM context_block_page_entries WHERE block_id IN (
            SELECT block_id FROM context_text_members WHERE item_sequence=NEW.item_sequence AND facet='previous_reply'
        )
    );
END;
