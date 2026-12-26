CREATE TABLE usage_source(
    gateway_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, generation TEXT NOT NULL,
    started_at TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, acknowledged INTEGER NOT NULL DEFAULT 0,
    open_since TEXT, open_epoch INTEGER NOT NULL DEFAULT 0,
    has_gap INTEGER NOT NULL DEFAULT 0, retired_before TEXT NOT NULL DEFAULT ''
);
CREATE TABLE usage_gaps(
    gateway_id TEXT NOT NULL, since TEXT NOT NULL, until_at TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY(gateway_id,since,reason)
);
CREATE TABLE usage_attempt(
    gateway_id TEXT NOT NULL, attempt_id TEXT NOT NULL, started_at TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY(gateway_id,attempt_id)
);
CREATE INDEX usage_recent ON usage_attempt(gateway_id,started_at DESC,attempt_id DESC);
CREATE TABLE usage_daily(
    gateway_id TEXT NOT NULL, day TEXT NOT NULL, provider_id TEXT NOT NULL,
    dimension TEXT NOT NULL, revision INTEGER NOT NULL, metrics TEXT NOT NULL,
    PRIMARY KEY(gateway_id,day,provider_id,dimension), UNIQUE(gateway_id,revision)
);
