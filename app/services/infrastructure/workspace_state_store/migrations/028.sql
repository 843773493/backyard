-- 会话生成动作已下线：运行账本不再保存生成状态，会话索引只保留任务配置来源。
ALTER TABLE persistent_task_runs RENAME TO persistent_task_runs_v29;
CREATE TABLE persistent_task_runs (
    run_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES persistent_tasks(task_id),
    task_revision INTEGER NOT NULL CHECK (task_revision >= 1),
    definition_revision INTEGER NOT NULL,
    trigger_key TEXT NOT NULL,
    trigger_hash TEXT NOT NULL,
    request_id TEXT,
    check_only INTEGER NOT NULL CHECK (check_only IN (0,1)),
    phase TEXT NOT NULL CHECK (phase IN ('pending','checking','delivering','delivered','checked','failed','suppressed','skipped')),
    decision_json TEXT CHECK (decision_json IS NULL OR json_valid(decision_json)),
    delivery_json TEXT CHECK (delivery_json IS NULL OR json_valid(delivery_json)),
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    trigger_type TEXT NOT NULL CHECK (trigger_type IN ('manual','interval','cron','external','execution_end')),
    scheduled_for TEXT,
    trigger_payload_json TEXT CHECK (trigger_payload_json IS NULL OR (json_valid(trigger_payload_json) AND json_type(trigger_payload_json) = 'object')),
    evaluation_json TEXT CHECK(evaluation_json IS NULL OR (json_valid(evaluation_json) AND json_type(evaluation_json) = 'object')),
    UNIQUE (task_id, trigger_key),
    FOREIGN KEY (task_id, definition_revision) REFERENCES persistent_task_definitions(task_id, definition_revision),
    CHECK ((trigger_type IN ('manual','external','execution_end') AND scheduled_for IS NULL) OR (trigger_type IN ('interval','cron') AND scheduled_for IS NOT NULL)),
    CHECK ((trigger_type IN ('external','execution_end')) = (trigger_payload_json IS NOT NULL))
);
INSERT INTO persistent_task_runs (
    run_sequence, run_id, task_id, task_revision, definition_revision, trigger_key, trigger_hash, request_id,
    check_only, phase, decision_json, delivery_json, error, created_at, updated_at, trigger_type, scheduled_for,
    trigger_payload_json, evaluation_json
)
SELECT run_sequence, run_id, task_id, task_revision, definition_revision, trigger_key, trigger_hash, request_id,
       check_only, phase, decision_json, delivery_json, error, created_at, updated_at, trigger_type, scheduled_for,
       trigger_payload_json, evaluation_json
FROM persistent_task_runs_v29 ORDER BY run_sequence;
DROP TABLE persistent_task_runs_v29;
CREATE INDEX persistent_task_run_pending ON persistent_task_runs(task_id, run_sequence)
WHERE phase IN ('pending','checking','delivering');
CREATE INDEX persistent_task_run_history ON persistent_task_runs(task_id, run_sequence);

DELETE FROM persistent_task_sessions WHERE source = 'generation';
ALTER TABLE persistent_task_sessions RENAME TO persistent_task_sessions_v29;
CREATE TABLE persistent_task_sessions (
    session_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES persistent_tasks(task_id),
    source TEXT NOT NULL CHECK(source IN ('configuration')),
    PRIMARY KEY(session_id, task_id, source)
) WITHOUT ROWID;
INSERT INTO persistent_task_sessions SELECT session_id, task_id, source FROM persistent_task_sessions_v29;
DROP TABLE persistent_task_sessions_v29;
CREATE INDEX persistent_task_sessions_by_task ON persistent_task_sessions(task_id, source, session_id);
