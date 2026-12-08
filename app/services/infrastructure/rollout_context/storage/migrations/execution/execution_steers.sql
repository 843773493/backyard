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
