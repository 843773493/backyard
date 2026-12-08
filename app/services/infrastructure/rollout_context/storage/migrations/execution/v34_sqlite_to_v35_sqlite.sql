DROP TRIGGER execution_queue_terminal;
DROP TRIGGER execution_queue_insert_revision;
DROP TRIGGER execution_queue_update_revision;
DROP INDEX execution_queue_single_active;
DROP INDEX execution_queue_runnable;
DROP INDEX execution_queue_scheduling;
DROP INDEX execution_queue_dispatch_order;
ALTER TABLE execution_queue RENAME TO execution_queue_v34;
CREATE TABLE IF NOT EXISTS execution_queue_revision (
    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id=1),
    revision INTEGER NOT NULL CHECK(revision>=0)
);
INSERT OR IGNORE INTO execution_queue_revision(singleton_id, revision) VALUES(1, 0);
CREATE TABLE IF NOT EXISTS execution_queue (
    checkpoint_ns TEXT NOT NULL,
    job_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    admission_commit_id INTEGER NOT NULL REFERENCES storage_commits(commit_id),
    input_json TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    queue_dispatch_policy TEXT NOT NULL CHECK(queue_dispatch_policy IN ('after_execution','after_execution_interrupt')),
    phase TEXT NOT NULL CHECK(phase IN ('queued','claimed','started','terminal')),
    claim_owner TEXT,
    claim_generation INTEGER NOT NULL DEFAULT 0 CHECK(claim_generation>=0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    queue_position INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0 CHECK(priority IN (0,1)),
    dispatch_order INTEGER,
    notice_selection_json TEXT,
    idle_eligible INTEGER NOT NULL CHECK(idle_eligible IN (0,1)),
    PRIMARY KEY(checkpoint_ns, job_id),
    UNIQUE(checkpoint_ns, admission_commit_id),
    UNIQUE(checkpoint_ns, execution_id),
    CHECK((phase='queued' AND claim_owner IS NULL AND claim_generation=0)
       OR (phase IN ('claimed','started') AND claim_owner IS NOT NULL AND claim_generation>0)
       OR phase='terminal')
);
CREATE UNIQUE INDEX IF NOT EXISTS execution_queue_single_active
    ON execution_queue(checkpoint_ns) WHERE phase IN ('claimed','started');
CREATE INDEX IF NOT EXISTS execution_queue_runnable
    ON execution_queue(checkpoint_ns, admission_commit_id) WHERE phase<>'terminal';
CREATE TRIGGER IF NOT EXISTS execution_queue_terminal
AFTER UPDATE OF outcome ON executions
WHEN NEW.outcome<>'unknown'
BEGIN
    UPDATE execution_queue SET phase='terminal', updated_at=NEW.updated_at
        WHERE execution_id=NEW.execution_id AND phase<>'terminal';
END;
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
CREATE TABLE execution_steers (
    checkpoint_ns TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    execution_id TEXT NOT NULL REFERENCES executions(execution_id),
    item_id TEXT NOT NULL UNIQUE REFERENCES item_catalog(item_id),
    message_id TEXT NOT NULL UNIQUE,
    submission_hash TEXT NOT NULL,
    accepted_commit_id INTEGER NOT NULL REFERENCES storage_commits(commit_id),
    status TEXT NOT NULL CHECK(status IN ('pending','applied','not_applied')),
    revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    reason TEXT,
    assembly_id TEXT REFERENCES context_assemblies(assembly_id),
    model_call_id TEXT,
    PRIMARY KEY(checkpoint_ns,execution_id,operation_id),
    CHECK((status='pending' AND reason IS NULL AND assembly_id IS NULL AND model_call_id IS NULL)
       OR (status='applied' AND reason IS NULL AND assembly_id IS NOT NULL AND model_call_id IS NOT NULL)
       OR (status='not_applied' AND reason IS NOT NULL AND assembly_id IS NULL AND model_call_id IS NULL))
);
CREATE INDEX execution_steers_execution ON execution_steers(execution_id,accepted_commit_id);
INSERT INTO execution_queue (
    checkpoint_ns,job_id,execution_id,admission_commit_id,input_json,input_hash,
    queue_dispatch_policy,phase,claim_owner,claim_generation,created_at,updated_at,
    queue_position,priority,dispatch_order,notice_selection_json,idle_eligible
)
SELECT checkpoint_ns,job_id,execution_id,admission_commit_id,input_json,input_hash,
    CASE delivery_policy WHEN 'after_turn' THEN 'after_execution' WHEN 'after_interrupt' THEN 'after_execution_interrupt' END,
    phase,claim_owner,claim_generation,created_at,updated_at,
    queue_position,priority,dispatch_order,notice_selection_json,0
FROM execution_queue_v34;
DROP TABLE execution_queue_v34;
DROP TABLE runtime_execution_wakeups;

CREATE TABLE IF NOT EXISTS runtime_execution_wakeups (
    admission_idempotency_key TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_item_id TEXT NOT NULL UNIQUE,
    execution_id TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL UNIQUE,
    agent_id TEXT NOT NULL,
    message_created_at TEXT NOT NULL,
    gateway_id TEXT,
    request_id TEXT,
    lease_id TEXT NOT NULL,
    lifecycle_generation INTEGER NOT NULL,
    lease_fencing_token INTEGER NOT NULL,
    queue_dispatch_policy TEXT NOT NULL CHECK(queue_dispatch_policy IN ('after_execution','after_execution_interrupt')),
    dispatch_generation INTEGER NOT NULL DEFAULT 0,
    dispatch_receipt_json TEXT,
    state TEXT NOT NULL CHECK(state IN ('pending','dispatched')),
    last_error TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runtime_execution_wakeup_state
    ON runtime_execution_wakeups(state, message_created_at, admission_idempotency_key);
