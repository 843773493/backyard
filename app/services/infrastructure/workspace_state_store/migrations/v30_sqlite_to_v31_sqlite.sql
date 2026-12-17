-- 完整历史覆盖归工作区原任务运行，逐个来源保存权威续点和已接受的累计结果。
CREATE TABLE persistent_task_history_runs (
    run_id TEXT PRIMARY KEY REFERENCES persistent_task_runs(run_id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE persistent_task_history_directories (
    run_id TEXT NOT NULL REFERENCES persistent_task_history_runs(run_id),
    target_index INTEGER NOT NULL,
    cursor TEXT,
    complete INTEGER NOT NULL DEFAULT 0 CHECK(complete IN (0, 1)),
    gap TEXT,
    PRIMARY KEY(run_id, target_index)
) WITHOUT ROWID;

CREATE TABLE persistent_task_history_sources (
    run_id TEXT NOT NULL,
    target_index INTEGER NOT NULL,
    thread_uri TEXT NOT NULL,
    boundary TEXT,
    cursor TEXT,
    batch_key TEXT,
    accepted_pages INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    complete INTEGER NOT NULL DEFAULT 0 CHECK(complete IN (0, 1)),
    invalidated INTEGER NOT NULL DEFAULT 0 CHECK(invalidated IN (0, 1)),
    gap TEXT,
    PRIMARY KEY(run_id, target_index, thread_uri),
    FOREIGN KEY(run_id, target_index) REFERENCES persistent_task_history_directories(run_id, target_index)
) WITHOUT ROWID;
CREATE INDEX persistent_task_history_pending ON persistent_task_history_sources(run_id, target_index, thread_uri)
    WHERE complete = 0;
