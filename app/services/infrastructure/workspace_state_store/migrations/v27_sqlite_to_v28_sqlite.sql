-- connection_id 后按 SQLite 行号定位最后受理的意图，保留原插入顺序。
CREATE INDEX mcp_connection_latest_operation ON mcp_connection_operations(connection_id);
