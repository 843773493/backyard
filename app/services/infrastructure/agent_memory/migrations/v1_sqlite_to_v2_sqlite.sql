CREATE TABLE memory_write_routes (
    operation_id TEXT PRIMARY KEY,
    origin_workspace_id TEXT NOT NULL,
    input_identity TEXT NOT NULL,
    target_json TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE memory_write_receipts (
    actor TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    input_identity TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    PRIMARY KEY(actor, operation_id)
) WITHOUT ROWID;

ALTER TABLE history_publications ADD COLUMN origin_actor TEXT;

CREATE TABLE history_publication_forwards (
    action_id TEXT NOT NULL REFERENCES memory_write_routes(operation_id),
    source_id TEXT NOT NULL,
    origin_workspace_id TEXT NOT NULL,
    gateway_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    connection_id TEXT,
    boundary TEXT NOT NULL,
    invalidated INTEGER NOT NULL DEFAULT 0 CHECK(invalidated IN (0,1)),
    PRIMARY KEY(action_id, source_id)
) WITHOUT ROWID;

CREATE INDEX history_publication_forward_routes ON history_publication_forwards(
    origin_workspace_id,gateway_id,workspace_id,connection_id,action_id,source_id
);

CREATE TABLE history_publication_early_withdrawals (
    actor TEXT NOT NULL,
    action_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY(actor,action_id,workspace_id,source_id)
) WITHOUT ROWID;
