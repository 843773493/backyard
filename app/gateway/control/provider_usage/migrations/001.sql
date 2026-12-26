CREATE TABLE usage_sources (
    gateway_id TEXT NOT NULL, workspace_id TEXT NOT NULL, generation TEXT NOT NULL,
    revision INTEGER NOT NULL, latest_revision INTEGER NOT NULL,
    started_at TEXT NOT NULL, synced_at TEXT NOT NULL,
    has_gap INTEGER NOT NULL, closed INTEGER NOT NULL, conflict INTEGER NOT NULL DEFAULT 0,
    open_epoch INTEGER NOT NULL, open_id TEXT NOT NULL,
    PRIMARY KEY(gateway_id, workspace_id)
) WITHOUT ROWID;

CREATE TABLE usage_days (
    gateway_id TEXT NOT NULL, workspace_id TEXT NOT NULL, day TEXT NOT NULL,
    provider_id TEXT NOT NULL, provider_source TEXT NOT NULL, model TEXT NOT NULL,
    purpose TEXT NOT NULL, credential_ref TEXT NOT NULL, credential_version TEXT NOT NULL,
    revision INTEGER NOT NULL, metrics TEXT NOT NULL,
    PRIMARY KEY(gateway_id, workspace_id, day, provider_id, provider_source, model, purpose,
                credential_ref, credential_version)
) WITHOUT ROWID;
CREATE INDEX usage_by_date ON usage_days(gateway_id, day);
CREATE INDEX usage_by_provider ON usage_days(gateway_id, provider_id, provider_source, day);

CREATE INDEX usage_choices_by_date ON usage_days(gateway_id, day, model, purpose, credential_ref, credential_version);

CREATE TABLE usage_provider_days (
    gateway_id TEXT NOT NULL, day TEXT NOT NULL, provider_id TEXT NOT NULL,
    provider_source TEXT NOT NULL, metrics TEXT NOT NULL,
    PRIMARY KEY(gateway_id, day, provider_id, provider_source)
) WITHOUT ROWID;
