CREATE TABLE extraction_results (
    source_id TEXT PRIMARY KEY,
    gateway_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision>0),
    input_id TEXT,
    policy_id TEXT,
    history_recheck_pending INTEGER NOT NULL DEFAULT 0 CHECK(history_recheck_pending IN (0,1))
) WITHOUT ROWID;

CREATE INDEX extraction_results_local_history ON extraction_results(workspace_id,session_id,thread_id);
CREATE INDEX extraction_results_pending_history ON extraction_results(workspace_id,session_id,thread_id)
    WHERE history_recheck_pending=1;

CREATE TABLE memory_entries (
    memory_id TEXT PRIMARY KEY,
    source_id TEXT REFERENCES extraction_results(source_id),
    audience TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    derived_text TEXT,
    edited_text TEXT,
    withdrawn INTEGER NOT NULL DEFAULT 0 CHECK(withdrawn IN (0,1)),
    source_valid INTEGER NOT NULL DEFAULT 1 CHECK(source_valid IN (0,1)),
    CHECK(derived_text IS NOT NULL OR edited_text IS NOT NULL)
) WITHOUT ROWID;

CREATE INDEX memory_source_entries ON memory_entries(source_id);
CREATE INDEX memory_visible_entries ON memory_entries(audience,memory_id)
    WHERE withdrawn=0 AND source_valid=1;

CREATE TABLE history_publications (
    action_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    input_revision TEXT NOT NULL
) WITHOUT ROWID;

CREATE INDEX history_publications_workspace ON history_publications(workspace_id,action_id);

CREATE TABLE history_memory_sources (
    memory_id TEXT PRIMARY KEY REFERENCES memory_entries(memory_id),
    action_id TEXT NOT NULL REFERENCES history_publications(action_id),
    gateway_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    connection_id TEXT,
    boundary TEXT NOT NULL,
    history_recheck_pending INTEGER NOT NULL DEFAULT 0 CHECK(history_recheck_pending IN (0,1))
) WITHOUT ROWID;

CREATE INDEX history_memory_source_lookup ON history_memory_sources(gateway_id,workspace_id,session_id,thread_id);
CREATE INDEX history_memory_action ON history_memory_sources(action_id) WHERE connection_id IS NOT NULL;
CREATE INDEX history_memory_local_source ON history_memory_sources(workspace_id,session_id,thread_id)
    WHERE connection_id IS NULL;
