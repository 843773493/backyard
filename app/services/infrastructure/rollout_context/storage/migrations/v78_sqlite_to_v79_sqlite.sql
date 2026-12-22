-- 历史 checkpoint 的坐标和恢复状态独立存储，正常退役只删除短寿命的行。
CREATE TABLE checkpoint_runtime (
    checkpoint_id TEXT PRIMARY KEY REFERENCES checkpoints(checkpoint_id) ON DELETE CASCADE,
    checkpoint_json TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    versions_seen_type TEXT NOT NULL,
    versions_seen_blob BLOB NOT NULL,
    versions_seen_length INTEGER NOT NULL,
    versions_seen_hash TEXT NOT NULL,
    pending_sends_type TEXT NOT NULL,
    pending_sends_blob BLOB NOT NULL,
    submitted_message_ranges_json TEXT NOT NULL DEFAULT '[]'
) WITHOUT ROWID;
INSERT INTO checkpoint_runtime
SELECT checkpoint_id, checkpoint_json, metadata_json, versions_seen_type, versions_seen_blob,
       versions_seen_length, versions_seen_hash, pending_sends_type, pending_sends_blob, submitted_message_ranges_json
FROM checkpoints WHERE runtime_retired=0;

UPDATE checkpoints SET
    metadata_json=json_remove(metadata_json,'$.backyard_graph_execution',
        '$.backyard_graph_recovery_shape','$.backyard_graph_recovery_extensions',
        '$.backyard_job_id','$.backyard_session_id','$.ls_integration','$.lc_agent_name','$.ls_provider'),
    checkpoint_json=json_remove(checkpoint_json,'$.id','$.v','$.ts')
WHERE runtime_retired=0;
DROP INDEX checkpoints_unretired_runtime;
ALTER TABLE checkpoints DROP COLUMN envelope_serializer_name;
ALTER TABLE checkpoints DROP COLUMN versions_seen_type;
ALTER TABLE checkpoints DROP COLUMN versions_seen_blob;
ALTER TABLE checkpoints DROP COLUMN versions_seen_length;
ALTER TABLE checkpoints DROP COLUMN versions_seen_hash;
ALTER TABLE checkpoints DROP COLUMN pending_sends_type;
ALTER TABLE checkpoints DROP COLUMN pending_sends_blob;
ALTER TABLE checkpoints DROP COLUMN pending_sends_length;
ALTER TABLE checkpoints DROP COLUMN pending_sends_hash;
ALTER TABLE checkpoints DROP COLUMN submitted_message_ranges_json;
ALTER TABLE checkpoints DROP COLUMN runtime_retired;
