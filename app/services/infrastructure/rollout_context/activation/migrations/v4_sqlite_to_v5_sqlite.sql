ALTER TABLE resource_activation_snapshots ADD COLUMN payload_retired INTEGER NOT NULL DEFAULT 0
    CHECK(payload_retired IN (0,1));
UPDATE resource_activation_schema_state SET activation_schema_version=5 WHERE singleton_id=1;
