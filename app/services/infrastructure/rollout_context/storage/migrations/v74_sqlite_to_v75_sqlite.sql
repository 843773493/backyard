-- 本地原文使用不可变 Item 坐标。Fork 省略的原件只留下来源和行号。
ALTER TABLE compaction_history_ranges RENAME TO rollout_old_compaction_history_ranges;
ALTER TABLE compaction_history_lines RENAME TO rollout_old_compaction_history_lines;

CREATE TABLE compaction_history_range_index (
    checkpoint_ns TEXT NOT NULL,
    line_start INTEGER NOT NULL CHECK(line_start>=1),
    line_count INTEGER NOT NULL CHECK(line_count>=1),
    adopted_control_sequence INTEGER NOT NULL REFERENCES control_events(control_sequence),
    item_sequence INTEGER REFERENCES item_catalog(item_sequence),
    source_session_id TEXT NOT NULL CHECK(length(source_session_id)>0),
    source_thread_id TEXT NOT NULL CHECK(length(source_thread_id)>0),
    detached_item_id TEXT,
    detached_revision TEXT,
    detached_hash TEXT,
    CHECK((item_sequence IS NOT NULL AND detached_item_id IS NULL AND detached_revision IS NULL AND detached_hash IS NULL)
       OR (item_sequence IS NULL AND detached_item_id IS NOT NULL AND detached_revision IS NOT NULL AND detached_hash IS NOT NULL)),
    PRIMARY KEY(checkpoint_ns,line_start)
) WITHOUT ROWID;
CREATE UNIQUE INDEX compaction_history_local_item
ON compaction_history_range_index(checkpoint_ns,item_sequence) WHERE item_sequence IS NOT NULL;
CREATE UNIQUE INDEX compaction_history_detached_item
ON compaction_history_range_index(checkpoint_ns,detached_item_id,detached_revision) WHERE item_sequence IS NULL;

INSERT INTO compaction_history_range_index
SELECT history.checkpoint_ns,history.line_start,history.line_count,history.adopted_control_sequence,item.item_sequence,
       history.source_session_id,history.source_thread_id,
       CASE WHEN item.item_sequence IS NULL THEN history.item_id END,
       CASE WHEN item.item_sequence IS NULL THEN history.source_revision END,
       CASE WHEN item.item_sequence IS NULL THEN history.content_hash END
FROM rollout_old_compaction_history_ranges history
LEFT JOIN item_catalog item ON item.item_id=history.item_id
    AND item.source_revision=history.source_revision AND item.content_hash=history.content_hash;

CREATE VIEW compaction_history_ranges AS
SELECT range.checkpoint_ns,COALESCE(item.item_id,range.detached_item_id) AS item_id,
       COALESCE(item.source_revision,range.detached_revision) AS source_revision,
       range.source_session_id,range.source_thread_id,
       COALESCE(item.content_hash,range.detached_hash) AS content_hash,
       2 AS render_version,range.line_start,range.line_count,range.adopted_control_sequence
FROM compaction_history_range_index range LEFT JOIN item_catalog item USING(item_sequence);

CREATE TABLE compaction_history_lines (
    checkpoint_ns TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_ordinal INTEGER NOT NULL CHECK(line_ordinal>=0),
    prefix TEXT NOT NULL,
    source_offset INTEGER,
    source_length INTEGER,
    source_hash BLOB,
    quoted INTEGER NOT NULL CHECK(quoted IN (0,1)),
    literal TEXT,
    CHECK((source_offset IS NULL AND source_length IS NULL AND source_hash IS NULL AND literal IS NOT NULL)
       OR (source_offset IS NOT NULL AND source_offset>=0 AND source_length IS NOT NULL AND source_length>0
           AND typeof(source_hash)='blob' AND length(source_hash)=32 AND literal IS NULL)),
    PRIMARY KEY(checkpoint_ns,line_start,line_ordinal),
    FOREIGN KEY(checkpoint_ns,line_start) REFERENCES compaction_history_range_index(checkpoint_ns,line_start)
) WITHOUT ROWID;

INSERT INTO compaction_history_lines
SELECT lines.* FROM rollout_old_compaction_history_lines lines
JOIN compaction_history_range_index range USING(checkpoint_ns,line_start)
WHERE range.item_sequence IS NOT NULL;
DROP TABLE rollout_old_compaction_history_lines;
DROP TABLE rollout_old_compaction_history_ranges;
