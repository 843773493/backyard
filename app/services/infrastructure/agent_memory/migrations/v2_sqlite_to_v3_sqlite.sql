-- 仅用于空库初始化。存量混合库没有获准的分配来源，打开前由 owner 拒绝。
CREATE TABLE memory_owner (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    scope TEXT NOT NULL CHECK(scope IN ('home','workspace')),
    owner_id TEXT NOT NULL CHECK(length(owner_id)>0)
);

DROP INDEX memory_visible_entries;
ALTER TABLE memory_entries DROP COLUMN audience;
ALTER TABLE memory_entries ADD COLUMN version INTEGER NOT NULL DEFAULT 1 CHECK(version>0);
CREATE INDEX memory_visible_entries ON memory_entries(memory_id) WHERE withdrawn=0 AND source_valid=1;

ALTER TABLE memory_write_receipts DROP COLUMN workspace_id;
CREATE UNIQUE INDEX memory_operation_owner ON memory_write_receipts(operation_id);
ALTER TABLE memory_write_routes RENAME COLUMN target_json TO route_json;
ALTER TABLE memory_write_routes ADD COLUMN handed_off INTEGER NOT NULL DEFAULT 0 CHECK(handed_off IN (0,1));
ALTER TABLE memory_write_routes ADD COLUMN edited_memory_id TEXT;
ALTER TABLE memory_write_routes ADD COLUMN prior_version INTEGER CHECK(
    (prior_version IS NULL AND edited_memory_id IS NULL)
    OR (handed_off=1 AND edited_memory_id IS NOT NULL AND prior_version IS NOT NULL AND prior_version>0)
);
CREATE INDEX personal_memory_edits ON memory_write_routes(edited_memory_id)
    WHERE edited_memory_id IS NOT NULL;
ALTER TABLE history_publication_forwards ADD COLUMN withdrawal_pending INTEGER NOT NULL DEFAULT 0
    CHECK(withdrawal_pending IN (0,1) AND withdrawal_pending<=invalidated);

DROP INDEX history_publications_workspace;
ALTER TABLE history_publications DROP COLUMN workspace_id;

DROP TABLE history_publication_early_withdrawals;
CREATE TABLE history_withdrawals (
    action_id TEXT NOT NULL,
    contribution_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    PRIMARY KEY(action_id,contribution_id)
) WITHOUT ROWID;
