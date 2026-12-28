-- v2 的未结算流即使没有文件位图也必须持有原日志。只有新登记的内存流才免除文件义务。
ALTER TABLE activity_streams ADD COLUMN process_format TEXT NOT NULL DEFAULT 'jsonl'
    CHECK ((process_format='jsonl' AND (process_files IS NULL OR process_files IN (1,3,5,7)))
        OR (process_format='memory' AND process_files IS NULL));
ALTER TABLE activity_streams ADD COLUMN started_at TEXT;
-- 只保留当前控制与终态的必要字段。展示代次、逐片内容和重播窗口不落盘。
ALTER TABLE activity_streams ADD COLUMN interrupt_fact TEXT;
ALTER TABLE activity_streams ADD COLUMN terminal_fact TEXT;

-- 只为调用方显式指定的身份保留冲突判定和原回执，不保存事件正文。
CREATE TABLE stream_receipts (
    stream_id TEXT NOT NULL REFERENCES activity_streams(stream_id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    digest BLOB NOT NULL,
    emitted_at TEXT NOT NULL,
    original_seq INTEGER NOT NULL,
    PRIMARY KEY(stream_id, event_id)
) WITHOUT ROWID;

-- 只保留未闭合的工具身份，恢复时交给原工具结果 owner 对账。
CREATE TABLE stream_pending_tools (
    stream_id TEXT NOT NULL REFERENCES activity_streams(stream_id) ON DELETE CASCADE,
    tool_execution_id TEXT NOT NULL,
    model_call_id TEXT,
    tool_call_id TEXT,
    tool_invocation_id TEXT,
    tool_attempt_id TEXT,
    tool_name TEXT,
    started_at TEXT,
    started_seq INTEGER NOT NULL,
    PRIMARY KEY (stream_id, tool_execution_id)
) WITHOUT ROWID;
