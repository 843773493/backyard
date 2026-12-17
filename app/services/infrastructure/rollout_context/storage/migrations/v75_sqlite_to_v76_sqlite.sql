-- 连续 superstep 共享冻结来源状态及其所属的封存请求。
ALTER TABLE checkpoint_context_source_snapshots RENAME TO rollout_old_source_snapshots;

CREATE TABLE checkpoint_context_source_versions (
    source_version_id INTEGER PRIMARY KEY,
    checkpoint_ns TEXT NOT NULL,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    source_count INTEGER NOT NULL CHECK(source_count>=0),
    source_assembly_id TEXT,
    state_set_id INTEGER REFERENCES checkpoint_context_source_sets(state_set_id)
);
CREATE UNIQUE INDEX checkpoint_context_source_identity
ON checkpoint_context_source_versions(
    session_id,thread_id,checkpoint_ns,COALESCE(source_assembly_id,''),COALESCE(state_set_id,0),source_count
);

-- 前缀 Fork 可仅导入状态边界，所以 checkpoint_id 不引用运行图。
CREATE TABLE checkpoint_context_source_uses (
    checkpoint_id TEXT PRIMARY KEY NOT NULL,
    source_version_id INTEGER NOT NULL REFERENCES checkpoint_context_source_versions(source_version_id)
) WITHOUT ROWID;

INSERT INTO checkpoint_context_source_versions(checkpoint_ns,session_id,thread_id,source_count,source_assembly_id,state_set_id)
SELECT DISTINCT checkpoint_ns,session_id,thread_id,source_count,source_assembly_id,state_set_id
FROM rollout_old_source_snapshots;

INSERT INTO checkpoint_context_source_uses
SELECT old.checkpoint_id,version.source_version_id FROM rollout_old_source_snapshots old
CROSS JOIN checkpoint_context_source_versions version ON version.session_id=old.session_id
 AND version.thread_id=old.thread_id AND version.checkpoint_ns=old.checkpoint_ns
 AND COALESCE(version.source_assembly_id,'')=COALESCE(old.source_assembly_id,'')
 AND COALESCE(version.state_set_id,0)=COALESCE(old.state_set_id,0)
 AND version.source_count=old.source_count;

DROP VIEW checkpoint_context_source_entries;
DROP TABLE rollout_old_source_snapshots;

CREATE VIEW checkpoint_context_source_snapshots AS
SELECT uses.checkpoint_id,version.checkpoint_ns,version.session_id,version.thread_id,
       version.source_count,version.source_assembly_id,version.state_set_id
FROM checkpoint_context_source_uses uses CROSS JOIN checkpoint_context_source_versions version USING(source_version_id);

CREATE VIEW checkpoint_context_source_entries AS
SELECT snapshot.checkpoint_id, snapshot.session_id, snapshot.thread_id,
    json_extract(entry.value, '$[0]') AS source_id,
    json_extract(entry.value, '$[1]') AS source_kind,
    json_extract(entry.value, '$[2]') AS name,
    json_extract(entry.value, '$[3]') AS binding_revision,
    json_extract(entry.value, '$[4]') AS tracking_status,
    json_extract(entry.value, '$[5]') AS latest_visible_committed_revision,
    json_extract(entry.value, '$[6]') AS latest_revision,
    json_extract(entry.value, '$[7]') AS state_revision,
    json_extract(entry.value, '$[8]') AS created_at,
    json_extract(entry.value, '$[9]') AS updated_at,
    json_extract(entry.value, '$[10]') AS selection_sequence,
    json_extract(entry.value, '$[11]') AS latest_visible_selection_sequence
FROM checkpoint_context_source_snapshots snapshot
CROSS JOIN checkpoint_context_source_sets sets USING(state_set_id)
CROSS JOIN json_each(sets.states_json) entry;
