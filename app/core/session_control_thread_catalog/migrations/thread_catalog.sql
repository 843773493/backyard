
CREATE TABLE IF NOT EXISTS thread_catalog (
    thread_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('main', 'child')),
    created_at TEXT NOT NULL,
    graph_id TEXT,
    graph_revision INTEGER CHECK (graph_revision >= 1),
    graph_schema_hash TEXT,
    capability_profile_hash TEXT,
    agent_id TEXT NOT NULL CHECK (length(agent_id) > 0),
    model_plan_id TEXT NOT NULL CHECK (length(model_plan_id) > 0),
    selection_revision INTEGER NOT NULL DEFAULT 1 CHECK (selection_revision >= 1),
    reasoning_effort TEXT CHECK (reasoning_effort IS NULL OR length(reasoning_effort) > 0),
    display_title TEXT CHECK (display_title IS NULL OR (kind='child' AND length(display_title)>0))
)
