-- 可见成员已由 membership 持久化；仅迁移同 ID 重试需要的提交顺序。
ALTER TABLE checkpoints ADD COLUMN submitted_message_ranges_json TEXT NOT NULL DEFAULT '[]';

UPDATE checkpoints
SET submitted_message_ranges_json = (
    SELECT json_group_array(json_array(ordered.start_message_sequence, ordered.end_message_sequence))
    FROM (
        SELECT ranges.start_message_sequence, ranges.end_message_sequence
        FROM checkpoint_channels channel
        JOIN context_view_ranges ranges ON ranges.view_id = channel.context_view_id
        WHERE channel.checkpoint_id = checkpoints.checkpoint_id
          AND channel.channel_name = 'messages' AND ranges.source_kind = 'messages'
        ORDER BY ranges.range_index
    ) ordered
);

DROP TABLE context_view_ranges;

CREATE TABLE checkpoint_context_source_sets (
    state_set_id INTEGER PRIMARY KEY,
    states_json TEXT NOT NULL UNIQUE
);

ALTER TABLE checkpoint_context_source_snapshots
ADD COLUMN state_set_id INTEGER REFERENCES checkpoint_context_source_sets(state_set_id);

CREATE TEMP TABLE rollout_source_set_migration AS
SELECT checkpoint_id, json_group_array(json_array(
    source_id, source_kind, name, binding_revision, tracking_status,
    latest_visible_committed_revision, latest_revision, state_revision, created_at,
    updated_at, selection_sequence, latest_visible_selection_sequence
)) AS states_json
FROM (SELECT * FROM checkpoint_context_source_states ORDER BY checkpoint_id, source_id)
GROUP BY checkpoint_id;

INSERT INTO checkpoint_context_source_sets(states_json)
SELECT DISTINCT states_json FROM rollout_source_set_migration ORDER BY states_json;

UPDATE checkpoint_context_source_snapshots AS snapshot
SET state_set_id = sets.state_set_id
FROM rollout_source_set_migration AS migration
JOIN checkpoint_context_source_sets AS sets USING(states_json)
WHERE snapshot.checkpoint_id = migration.checkpoint_id;

DROP TABLE rollout_source_set_migration;
DROP TABLE checkpoint_context_source_states;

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
FROM checkpoint_context_source_snapshots AS snapshot
CROSS JOIN checkpoint_context_source_sets AS sets ON sets.state_set_id = snapshot.state_set_id
CROSS JOIN json_each(sets.states_json) AS entry;

-- 退役请求的消费与正文引用使用保留的 selection；完整 ref 清单只服务精确重放。
DELETE FROM assembly_item_refs WHERE assembly_id IN (
    SELECT assembly_id FROM context_assemblies WHERE replay_retired_at IS NOT NULL
);
