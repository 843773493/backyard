-- 仅在父工具未结清时保留对账定位和精简回执，不保存参数、脚本、预览或结果正文。
CREATE TABLE stream_pending_subcalls (
    stream_id TEXT NOT NULL,
    tool_execution_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0 AND sequence < 100),
    operation_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    target TEXT,
    status TEXT NOT NULL,
    settings_key TEXT,
    settings_ack TEXT,
    PRIMARY KEY (stream_id, tool_execution_id, sequence),
    FOREIGN KEY (stream_id, tool_execution_id)
        REFERENCES stream_pending_tools(stream_id, tool_execution_id) ON DELETE CASCADE
) WITHOUT ROWID;
