-- 压缩历史仅引用本地 Item 或冻结来源。旧 Fork 未记录被裁掉的序号，不能从行号猜测。
DROP VIEW compaction_history_ranges;
CREATE TEMP TABLE previous_history_ranges AS SELECT * FROM compaction_history_range_index;
CREATE TEMP TABLE previous_history_lines AS SELECT * FROM compaction_history_lines;
DELETE FROM compaction_history_lines;
DROP TABLE compaction_history_range_index;
CREATE TABLE compaction_history_range_index (
    checkpoint_ns TEXT NOT NULL,
    line_start INTEGER NOT NULL CHECK(line_start>=1),
    line_count INTEGER NOT NULL CHECK(line_count>=1),
    adopted_control_sequence INTEGER NOT NULL REFERENCES control_events(control_sequence),
    item_sequence INTEGER REFERENCES item_catalog(item_sequence),
    source_session_id TEXT NOT NULL CHECK(length(source_session_id)>0),
    source_thread_id TEXT NOT NULL CHECK(length(source_thread_id)>0),
    detached_item_id TEXT,
    detached_item_sequence INTEGER CHECK(detached_item_sequence>0),
    CHECK((item_sequence IS NOT NULL AND detached_item_id IS NULL AND detached_item_sequence IS NULL)
       OR (item_sequence IS NULL AND detached_item_id IS NOT NULL)),
    PRIMARY KEY(checkpoint_ns,line_start)
) WITHOUT ROWID;
CREATE UNIQUE INDEX compaction_history_local_item
ON compaction_history_range_index(checkpoint_ns,item_sequence) WHERE item_sequence IS NOT NULL;
CREATE UNIQUE INDEX compaction_history_detached_item
ON compaction_history_range_index(checkpoint_ns,detached_item_id,source_session_id,source_thread_id)
WHERE item_sequence IS NULL;
INSERT INTO compaction_history_range_index
SELECT checkpoint_ns,line_start,line_count,adopted_control_sequence,item_sequence,
       source_session_id,source_thread_id,detached_item_id,NULL FROM previous_history_ranges;
INSERT INTO compaction_history_lines SELECT * FROM previous_history_lines;
DROP TABLE previous_history_lines;
DROP TABLE previous_history_ranges;
CREATE VIEW compaction_history_ranges AS
SELECT range.checkpoint_ns,COALESCE(item.item_id,range.detached_item_id) AS item_id,
       COALESCE(range.item_sequence,range.detached_item_sequence) AS item_sequence,
       range.source_session_id,range.source_thread_id,
       2 AS render_version,range.line_start,range.line_count,range.adopted_control_sequence
FROM compaction_history_range_index range LEFT JOIN item_catalog item USING(item_sequence);
