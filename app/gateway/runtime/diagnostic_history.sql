CREATE TABLE resource_history (
    gateway_id TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    collection_id TEXT NOT NULL,
    source TEXT NOT NULL,
    generation TEXT NOT NULL,
    precision TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    last_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    observed_ms REAL NOT NULL,
    cpu_ms REAL NOT NULL,
    memory_ms REAL NOT NULL,
    peak_bytes INTEGER NOT NULL,
    process_count INTEGER,
    PRIMARY KEY (gateway_id, precision, at_ms, instance_id, source, generation, collection_id)
);
CREATE INDEX resource_expiry ON resource_history(precision, at_ms);

CREATE TABLE http_history (
    gateway_id TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    collection_id TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    scope TEXT NOT NULL,
    last_ms INTEGER NOT NULL,
    failures INTEGER NOT NULL,
    duration_ms REAL NOT NULL,
    histogram TEXT NOT NULL,
    PRIMARY KEY (gateway_id, at_ms, instance_id, scope, collection_id)
);
CREATE INDEX http_expiry ON http_history(at_ms);

CREATE TABLE collection_coverage (
    gateway_id TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    collection_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    through_ms INTEGER NOT NULL,
    closed INTEGER NOT NULL,
    gap_ms INTEGER,
    PRIMARY KEY (gateway_id, instance_id, collection_id)
);
CREATE INDEX coverage_expiry ON collection_coverage(through_ms);
CREATE INDEX coverage_gateway_time ON collection_coverage(gateway_id, through_ms);
