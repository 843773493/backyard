-- 资源激活的归属与版本由 assembly binding 持有。控制事件只保留切点及采用身份。
UPDATE control_events
SET payload_json=json_remove(payload_json,'$.resource_activation_refs')
WHERE control_kind IN ('checkpoint_created','rewind','history_replay','compaction')
  AND json_type(payload_json,'$.resource_activation_refs') IS NOT NULL;

-- 控制事件只在原 SQLite 提交中读取，历史 hash 链没有校验方。
ALTER TABLE control_events DROP COLUMN previous_event_hash;
ALTER TABLE control_events DROP COLUMN event_hash;

-- 原文范围只保留冻结定位所需的 owner、版本和摘要；其余元数据归 canonical Item。
ALTER TABLE compaction_history_ranges RENAME TO rollout_old_compaction_history_ranges;
ALTER TABLE compaction_history_lines RENAME TO rollout_old_compaction_history_lines;

CREATE TABLE compaction_history_ranges (
    checkpoint_ns TEXT NOT NULL,
    item_id TEXT NOT NULL,
    source_revision TEXT NOT NULL,
    source_session_id TEXT NOT NULL CHECK(length(source_session_id)>0),
    source_thread_id TEXT NOT NULL CHECK(length(source_thread_id)>0),
    content_hash TEXT NOT NULL CHECK(length(content_hash)>0),
    render_version INTEGER NOT NULL CHECK(render_version=2),
    line_start INTEGER NOT NULL CHECK(line_start>=1),
    line_count INTEGER NOT NULL CHECK(line_count>=1),
    adopted_control_sequence INTEGER NOT NULL REFERENCES control_events(control_sequence),
    PRIMARY KEY(checkpoint_ns,item_id,source_revision),
    UNIQUE(checkpoint_ns,line_start)
);

INSERT INTO compaction_history_ranges
SELECT checkpoint_ns,item_id,source_revision,json_extract(ref_json,'$.session_id'),
       json_extract(ref_json,'$.thread_id'),json_extract(ref_json,'$.content_hash'),
       render_version,line_start,line_count,adopted_control_sequence
FROM rollout_old_compaction_history_ranges;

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

INSERT INTO compaction_history_lines SELECT * FROM rollout_old_compaction_history_lines;
DROP TABLE rollout_old_compaction_history_lines;
DROP TABLE rollout_old_compaction_history_ranges;
