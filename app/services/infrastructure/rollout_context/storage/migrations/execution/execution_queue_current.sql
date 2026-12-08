CREATE TABLE IF NOT EXISTS execution_queue_revision (
    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id=1),
    revision INTEGER NOT NULL CHECK(revision>=0)
);
INSERT OR IGNORE INTO execution_queue_revision(singleton_id, revision) VALUES(1, 0);
CREATE TABLE IF NOT EXISTS execution_queue (
    checkpoint_ns TEXT NOT NULL,
    job_id TEXT,
    execution_id TEXT,
    admission_commit_id INTEGER NOT NULL REFERENCES storage_commits(commit_id),
    input_json TEXT,
    input_hash TEXT,
    queue_dispatch_policy TEXT NOT NULL CHECK(queue_dispatch_policy IN ('after_execution','after_execution_interrupt','supplement')),
    phase TEXT NOT NULL CHECK(phase IN ('queued','claimed','started','terminal')),
    claim_owner TEXT,
    claim_generation INTEGER NOT NULL DEFAULT 0 CHECK(claim_generation>=0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    queue_position INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0 CHECK(priority IN (0,1)),
    dispatch_order INTEGER,
    human_text_admitted INTEGER CHECK(human_text_admitted IS NULL OR human_text_admitted=1),
    notice_selection_json TEXT,
    idle_eligible INTEGER NOT NULL CHECK(idle_eligible IN (0,1)),
    composer_operation_id TEXT,
    composer_submission_hash TEXT,
    composer_message_id TEXT,
    composer_received_commit_id INTEGER UNIQUE REFERENCES storage_commits(commit_id),
    composer_result TEXT CHECK(composer_result IN ('opened','applied','withdrawn')),
    composer_target_execution_id TEXT REFERENCES executions(execution_id),
    composer_assembly_id TEXT REFERENCES context_assemblies(assembly_id) DEFERRABLE INITIALLY DEFERRED,
    UNIQUE(checkpoint_ns, composer_operation_id),
    UNIQUE(checkpoint_ns, composer_message_id),
    UNIQUE(checkpoint_ns, job_id),
    UNIQUE(checkpoint_ns, admission_commit_id),
    UNIQUE(checkpoint_ns, execution_id),
    CHECK((composer_operation_id IS NULL AND composer_submission_hash IS NULL AND composer_message_id IS NULL
           AND composer_received_commit_id IS NULL AND composer_result IS NULL
           AND composer_target_execution_id IS NULL AND composer_assembly_id IS NULL AND job_id IS NOT NULL)
       OR (composer_operation_id IS NOT NULL AND composer_submission_hash IS NOT NULL AND composer_message_id IS NOT NULL
           AND composer_received_commit_id IS NOT NULL AND priority=0
           AND CASE
             WHEN composer_result IS NULL THEN job_id IS NULL AND phase='queued'
                  AND composer_target_execution_id IS NULL AND composer_assembly_id IS NULL
             WHEN composer_result='opened' THEN job_id IS NOT NULL AND composer_target_execution_id IS NULL AND composer_assembly_id IS NULL
             WHEN composer_result='applied' THEN job_id IS NULL AND phase='terminal'
                  AND composer_target_execution_id IS NOT NULL AND composer_assembly_id IS NOT NULL
             WHEN composer_result='withdrawn' THEN job_id IS NULL AND phase='terminal'
                  AND composer_target_execution_id IS NULL AND composer_assembly_id IS NULL
           END)),
    CHECK((job_id IS NULL AND execution_id IS NULL AND input_json IS NULL AND input_hash IS NULL)
       OR (job_id IS NOT NULL AND execution_id IS NOT NULL AND input_json IS NOT NULL AND input_hash IS NOT NULL)),
    CHECK((phase='queued' AND claim_owner IS NULL AND claim_generation=0)
       OR (phase IN ('claimed','started') AND claim_owner IS NOT NULL AND claim_generation>0)
       OR phase='terminal')
);
CREATE UNIQUE INDEX IF NOT EXISTS execution_queue_single_active
    ON execution_queue(checkpoint_ns) WHERE phase IN ('claimed','started');
CREATE INDEX IF NOT EXISTS execution_queue_runnable
    ON execution_queue(checkpoint_ns, admission_commit_id) WHERE phase<>'terminal';
CREATE TRIGGER IF NOT EXISTS execution_queue_insert_revision AFTER INSERT ON execution_queue
BEGIN
    UPDATE execution_queue_revision SET revision=revision+1 WHERE singleton_id=1;
END;
CREATE TRIGGER IF NOT EXISTS execution_queue_update_revision AFTER UPDATE ON execution_queue
BEGIN
    UPDATE execution_queue_revision SET revision=revision+1 WHERE singleton_id=1;
END;
CREATE INDEX execution_queue_scheduling ON execution_queue(checkpoint_ns,priority,queue_position) WHERE phase='queued';
CREATE INDEX execution_queue_dispatch_order ON execution_queue(dispatch_order);
-- 未领取输入的冻结内容；顺序、方式和结算仍只属于 execution_queue。
CREATE TABLE composer_input_payloads (
    received_commit_id INTEGER PRIMARY KEY REFERENCES execution_queue(composer_received_commit_id),
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL
);

CREATE INDEX composer_queue_applied_assembly ON execution_queue(composer_assembly_id) WHERE composer_assembly_id IS NOT NULL;
