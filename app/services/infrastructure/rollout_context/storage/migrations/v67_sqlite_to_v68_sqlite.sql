-- 每个原文行使用已经冻结的范围首行定位，避免重复保存原件身份和第二棵索引。
ALTER TABLE compaction_history_lines RENAME TO rollout_old_compaction_history_lines;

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
    FOREIGN KEY(checkpoint_ns,line_start) REFERENCES compaction_history_ranges(checkpoint_ns,line_start)
) WITHOUT ROWID;

INSERT INTO compaction_history_lines
SELECT old.checkpoint_ns,range.line_start,old.line_ordinal,old.prefix,old.source_offset,
       old.source_length,unhex(old.source_hash),old.quoted,old.literal
FROM rollout_old_compaction_history_lines old
LEFT JOIN compaction_history_ranges range USING(checkpoint_ns,item_id,source_revision);
DROP TABLE rollout_old_compaction_history_lines;
