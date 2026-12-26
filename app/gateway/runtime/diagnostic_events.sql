CREATE TABLE diagnostic_events (
    gateway_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    service TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    reason TEXT NOT NULL,
    exit_code INTEGER,
    signal TEXT,
    recovered_ms INTEGER,
    log_instance TEXT,
    device TEXT,
    inode TEXT,
    PRIMARY KEY (gateway_id, kind, service, instance_id)
);
CREATE INDEX diagnostic_events_time ON diagnostic_events(gateway_id, at_ms DESC);
CREATE INDEX diagnostic_events_expiry ON diagnostic_events(at_ms);
CREATE INDEX diagnostic_events_open ON diagnostic_events(gateway_id, kind, service) WHERE recovered_ms IS NULL;
