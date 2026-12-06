ALTER TABLE communication_inbox ADD COLUMN collaboration_json TEXT
    CHECK (collaboration_json IS NULL OR json_valid(collaboration_json));
ALTER TABLE communication_outbox ADD COLUMN collaboration_json TEXT
    CHECK (collaboration_json IS NULL OR json_valid(collaboration_json));

-- 接受顺序永不依赖时钟，升级前保留原插入顺序。
ALTER TABLE communication_inbox ADD COLUMN acceptance_sequence INTEGER;
UPDATE communication_inbox SET acceptance_sequence = rowid;
CREATE UNIQUE INDEX communication_inbox_acceptance_sequence ON communication_inbox(acceptance_sequence);
CREATE TRIGGER communication_inbox_assign_sequence AFTER INSERT ON communication_inbox
WHEN NEW.acceptance_sequence IS NULL
BEGIN
    UPDATE communication_inbox
       SET acceptance_sequence = coalesce((SELECT max(acceptance_sequence) FROM communication_inbox), 0) + 1
     WHERE communication_id = NEW.communication_id;
END;
CREATE INDEX communication_inbox_pending_scope
    ON communication_inbox(source_gateway_id, source_workspace_id, source_session_id, source_thread_id,
                           target_thread_id, acceptance_sequence)
    WHERE state = 'target_accepted';
CREATE INDEX communication_inbox_bound_job ON communication_inbox(job_id, acceptance_sequence)
    WHERE state = 'execution_bound';
CREATE INDEX communication_inbox_bound_admission ON communication_inbox(admission_id, acceptance_sequence)
    WHERE state = 'execution_bound';
CREATE INDEX collaboration_fanouts_pending_target
    ON collaboration_fanouts(json_extract(wakeup_json,'$.target_thread_id'), ledger_revision)
    WHERE state='pending' AND wakeup_receipt_json IS NULL;

CREATE TABLE communication_withdrawals (
    operation_id TEXT PRIMARY KEY NOT NULL,
    scope_json TEXT NOT NULL CHECK (json_valid(scope_json)),
    through_sequence INTEGER NOT NULL CHECK (through_sequence >= 0),
    before_sequence INTEGER NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0 CHECK (completed IN (0, 1))
) STRICT;
CREATE TABLE communication_withdrawal_results (
    operation_id TEXT NOT NULL REFERENCES communication_withdrawals(operation_id),
    acceptance_sequence INTEGER NOT NULL,
    communication_id TEXT NOT NULL REFERENCES communication_inbox(communication_id),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    PRIMARY KEY (operation_id, acceptance_sequence)
) STRICT;
