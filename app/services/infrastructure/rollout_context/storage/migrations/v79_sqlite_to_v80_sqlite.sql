-- 运行检查点独立排序，无历史变化时可以共享同一 view；只有独立控制动作保留事件。
ALTER TABLE checkpoints ADD COLUMN control_sequence INTEGER;
UPDATE checkpoints SET control_sequence=COALESCE(
    (SELECT event.control_sequence FROM control_events event
     WHERE event.checkpoint_id=checkpoints.checkpoint_id AND event.control_kind='checkpoint_created'
     ORDER BY event.control_sequence LIMIT 1),
    (SELECT view.control_sequence FROM context_views view WHERE view.view_id=checkpoints.view_id)
);
CREATE UNIQUE INDEX checkpoints_control_sequence ON checkpoints(control_sequence);
DROP INDEX IF EXISTS checkpoint_view_namespace_commit;
CREATE INDEX checkpoint_view_namespace_commit ON checkpoints(view_id,checkpoint_ns,commit_id DESC,control_sequence DESC);
ALTER TABLE branches ADD COLUMN last_context_rewrite_sequence INTEGER NOT NULL DEFAULT 0;
UPDATE branches SET last_context_rewrite_sequence=latest.control_sequence
FROM (
    SELECT event.branch_id,MAX(event.control_sequence) AS control_sequence FROM control_events event
    WHERE event.control_kind='checkpoint_created'
    AND json_type(event.payload_json,'$.context_append_only') IS NOT 'true'
    GROUP BY event.branch_id
) latest WHERE latest.branch_id=branches.branch_id;
DELETE FROM control_events
WHERE control_kind='checkpoint_created' AND control_sequence NOT IN (
    SELECT control_sequence FROM context_epoch_transitions WHERE control_sequence IS NOT NULL
) AND NOT EXISTS (
    SELECT 1 FROM checkpoints checkpoint
    WHERE checkpoint.checkpoint_id=control_events.checkpoint_id AND checkpoint.checkpoint_kind='compaction'
);

-- 退役请求的创建键留在原封存行，草稿登记及其三个索引可以直接回收。
ALTER TABLE context_assemblies ADD COLUMN retired_plan_creation_key TEXT;
CREATE UNIQUE INDEX retired_assembly_plan ON context_assemblies(plan_id,session_id,thread_id)
WHERE retired_plan_creation_key IS NOT NULL;
CREATE UNIQUE INDEX retired_assembly_creation ON context_assemblies(session_id,thread_id,retired_plan_creation_key)
WHERE retired_plan_creation_key IS NOT NULL;

-- 失败回执在下一次封存成功后仍有效，生命周期独立于草稿正文。
ALTER TABLE context_plan_seal_failures RENAME TO rollout_previous_seal_failures;
CREATE TABLE context_plan_seal_failures (
    failure_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 0),
    seal_idempotency_key TEXT NOT NULL,
    error_code TEXT NOT NULL,
    created_at TEXT NOT NULL
);
INSERT INTO context_plan_seal_failures SELECT * FROM rollout_previous_seal_failures;
DROP TABLE rollout_previous_seal_failures;

UPDATE context_assemblies AS assembly
SET retired_plan_creation_key=plan.plan_creation_idempotency_key
FROM context_plans plan
WHERE assembly.replay_retired_at IS NOT NULL AND plan.plan_state='sealed'
AND (plan.session_id,plan.thread_id,plan.plan_id,plan.assembly_id)=
    (assembly.session_id,assembly.thread_id,assembly.plan_id,assembly.assembly_id);
DELETE FROM context_plans AS plan WHERE EXISTS (
    SELECT 1 FROM context_assemblies assembly WHERE assembly.assembly_id=plan.assembly_id
    AND assembly.retired_plan_creation_key IS NOT NULL
    AND (assembly.session_id,assembly.thread_id,assembly.plan_id)=
        (plan.session_id,plan.thread_id,plan.plan_id)
);

-- 冻结来源的身份、显示信息及内容版本可以跨检查点共用；
-- 状态行只保存每次采用的顺序和时间。
CREATE TABLE checkpoint_context_source_descriptions (
    description_id INTEGER PRIMARY KEY,
    description_json TEXT NOT NULL UNIQUE
);
CREATE TABLE checkpoint_context_source_states (
    state_id INTEGER PRIMARY KEY,
    description_id INTEGER NOT NULL REFERENCES checkpoint_context_source_descriptions(description_id),
    selection_json TEXT NOT NULL,
    UNIQUE(description_id,selection_json)
);
CREATE TEMP VIEW rollout_previous_source_state_parts AS
SELECT sets.state_set_id,entry.key AS ordinal,
    json_array(entry.value->>'$[0]',entry.value->>'$[1]',entry.value->>'$[2]',entry.value->>'$[3]',
        entry.value->>'$[4]',entry.value->>'$[5]',entry.value->>'$[6]',entry.value->>'$[8]') AS description_json,
    json_array(entry.value->>'$[7]',entry.value->>'$[9]',entry.value->>'$[10]',entry.value->>'$[11]') AS selection_json
FROM checkpoint_context_source_sets sets CROSS JOIN json_each(sets.states_json) entry;
INSERT INTO checkpoint_context_source_descriptions(description_json)
SELECT DISTINCT description_json FROM rollout_previous_source_state_parts;
INSERT INTO checkpoint_context_source_states(description_id,selection_json)
SELECT DISTINCT description.description_id,part.selection_json FROM rollout_previous_source_state_parts part
CROSS JOIN checkpoint_context_source_descriptions description USING(description_json);

DROP VIEW checkpoint_context_source_entries;
UPDATE checkpoint_context_source_sets AS sets
SET states_json=(
    SELECT json_group_array(state.state_id ORDER BY part.ordinal)
    FROM rollout_previous_source_state_parts part
    CROSS JOIN checkpoint_context_source_descriptions description USING(description_json)
    CROSS JOIN checkpoint_context_source_states state USING(description_id,selection_json)
    WHERE part.state_set_id=sets.state_set_id
);
DROP VIEW rollout_previous_source_state_parts;
ALTER TABLE checkpoint_context_source_sets RENAME COLUMN states_json TO state_ids_json;

CREATE VIEW checkpoint_context_source_entries AS
SELECT snapshot.checkpoint_id, snapshot.session_id, snapshot.thread_id,
    description.description_json->>'$[0]' AS source_id,
    description.description_json->>'$[1]' AS source_kind,
    description.description_json->>'$[2]' AS name,
    description.description_json->>'$[3]' AS binding_revision,
    description.description_json->>'$[4]' AS tracking_status,
    description.description_json->>'$[5]' AS latest_visible_committed_revision,
    description.description_json->>'$[6]' AS latest_revision,
    state.selection_json->>'$[0]' AS state_revision,
    description.description_json->>'$[7]' AS created_at,
    state.selection_json->>'$[1]' AS updated_at,
    state.selection_json->>'$[2]' AS selection_sequence,
    state.selection_json->>'$[3]' AS latest_visible_selection_sequence
FROM checkpoint_context_source_snapshots snapshot
CROSS JOIN checkpoint_context_source_sets sets USING(state_set_id)
CROSS JOIN json_each(sets.state_ids_json) entry
CROSS JOIN checkpoint_context_source_states state ON state.state_id=entry.value
CROSS JOIN checkpoint_context_source_descriptions description USING(description_id);

-- JSONL 只登记一对事务边界，fsync 由写入协调器执行。
-- 消息坐标由 messages 持有，数字 commit_id 唯一定位提交及所属 Item。
CREATE TABLE rollout_storage_commits (
    commit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    jsonl_start_offset INTEGER NOT NULL,
    jsonl_end_offset INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    commit_kind TEXT NOT NULL DEFAULT 'item_convergence',
    commit_mode TEXT NOT NULL DEFAULT 'item_bearing',
    jsonl_record_count INTEGER NOT NULL DEFAULT 0,
    subject_id TEXT,
    idempotency_value BLOB CHECK(
        idempotency_value IS NULL OR typeof(idempotency_value)='text'
        OR (typeof(idempotency_value)='blob' AND length(idempotency_value)=32)
        OR (idempotency_value IN (1,2,3) AND subject_id IS NOT NULL)
    ),
    idempotency_key TEXT GENERATED ALWAYS AS (
        CASE idempotency_value
            WHEN 1 THEN 'assembly:'||subject_id
            WHEN 2 THEN 'checkpoint-view:'||subject_id
            WHEN 3 THEN 'internal-terminal:'||subject_id||':'||outcome
            ELSE CASE WHEN typeof(idempotency_value)='blob'
                THEN 'items:sha256:jcs:v1:'||lower(hex(idempotency_value)) ELSE idempotency_value END
        END
    ) VIRTUAL,
    outcome TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
INSERT INTO rollout_storage_commits(commit_id,jsonl_start_offset,jsonl_end_offset,status,created_at,
    commit_kind,commit_mode,jsonl_record_count,subject_id,idempotency_value,outcome,metadata_json)
SELECT commit_id,jsonl_start_offset,jsonl_end_offset,status,created_at,commit_kind,commit_mode,
    jsonl_record_count,subject_id,
    CASE idempotency_key
        WHEN 'assembly:'||subject_id THEN 1
        WHEN 'checkpoint-view:'||subject_id THEN 2
        WHEN 'internal-terminal:'||subject_id||':'||outcome THEN 3
        ELSE CASE WHEN substr(idempotency_key,1,20)='items:sha256:jcs:v1:'
            AND length(idempotency_key)=84 AND substr(idempotency_key,21) NOT GLOB '*[^0-9a-f]*'
            THEN unhex(substr(idempotency_key,21)) ELSE idempotency_key END
    END,
    outcome,metadata_json
FROM storage_commits ORDER BY commit_id;
UPDATE sqlite_sequence SET seq=MAX(seq,COALESCE((SELECT seq FROM sqlite_sequence WHERE name='storage_commits'),0))
WHERE name='rollout_storage_commits';
DROP TABLE storage_commits;
ALTER TABLE rollout_storage_commits RENAME TO storage_commits;
CREATE INDEX storage_commits_idempotency_index ON storage_commits(commit_kind,subject_id,idempotency_value);

-- 同一历史 owner 的身份只保存一次。关系键、顺序和原目标不变。
ALTER TABLE canonical_item_relations RENAME TO rollout_previous_canonical_relations;
CREATE TABLE canonical_relation_owners (
    owner_id INTEGER PRIMARY KEY,
    owner_json TEXT NOT NULL UNIQUE CHECK(json_valid(owner_json) AND json_type(owner_json)='object')
);
INSERT INTO canonical_relation_owners(owner_json)
SELECT DISTINCT json_patch('{}',json_object(
    'target_session_id',target_ref->>'target_session_id','target_thread_id',target_ref->>'target_thread_id'
))
FROM rollout_previous_canonical_relations
WHERE target_ref->>'target_session_id' IS NOT NULL OR target_ref->>'target_thread_id' IS NOT NULL;

CREATE TABLE canonical_item_relations (
    item_sequence INTEGER NOT NULL REFERENCES item_catalog(item_sequence) ON DELETE CASCADE,
    relation_ordinal INTEGER NOT NULL CHECK(relation_ordinal>=0),
    relation TEXT NOT NULL CHECK(relation IN ('derived_from','replaces')),
    target_ref TEXT NOT NULL CHECK(json_valid(target_ref) AND json_type(target_ref)='object'),
    target_owner_id INTEGER REFERENCES canonical_relation_owners(owner_id),
    PRIMARY KEY(item_sequence,relation_ordinal)
) WITHOUT ROWID;
INSERT INTO canonical_item_relations
SELECT previous.item_sequence,previous.relation_ordinal,previous.relation,
    json_remove(previous.target_ref,'$.relation','$.target_session_id','$.target_thread_id'),owner.owner_id
FROM rollout_previous_canonical_relations previous
LEFT JOIN canonical_relation_owners owner ON owner.owner_json=json_patch('{}',json_object(
    'target_session_id',previous.target_ref->>'target_session_id','target_thread_id',previous.target_ref->>'target_thread_id'
))
ORDER BY previous.item_sequence,previous.relation_ordinal;
DROP TABLE rollout_previous_canonical_relations;

CREATE INDEX canonical_relation_replaces_call
ON canonical_item_relations(json_extract(target_ref,'$.target_model_call_id'),item_sequence)
WHERE relation='replaces' AND json_extract(target_ref,'$.target_kind')='projection_message';
CREATE INDEX canonical_relation_replaces_message
ON canonical_item_relations(json_extract(target_ref,'$.target_id'),item_sequence)
WHERE relation='replaces' AND json_extract(target_ref,'$.target_kind')='projection_message';
CREATE INDEX canonical_relation_replaces_item
ON canonical_item_relations(item_sequence)
WHERE relation='replaces' AND json_extract(target_ref,'$.target_kind')='canonical_item';

CREATE VIEW canonical_item_relation_targets AS
SELECT edge.item_sequence,edge.relation_ordinal,edge.relation,
    edge.target_ref->>'target_kind' AS target_kind,edge.target_ref->>'target_id' AS target_id,
    owner.owner_json->>'target_session_id' AS target_session_id,
    owner.owner_json->>'target_thread_id' AS target_thread_id,
    json_patch(json_set(edge.target_ref,'$.relation',edge.relation),COALESCE(owner.owner_json,'{}')) AS target_ref
FROM canonical_item_relations edge LEFT JOIN canonical_relation_owners owner ON owner.owner_id=edge.target_owner_id;

-- 成员块的内部身份保持相同 SHA-256，直接存 32 字节，避免在表和唯一索引重复 hex。
UPDATE context_membership_blocks
SET content_hash=CASE WHEN content_hash GLOB 'sha256:jcs:v1:*' AND length(content_hash)=78
    THEN unhex(substr(content_hash,15)) END;

-- 两种常见成员来源使用单字节；逻辑列仍为原来源名称。
DROP INDEX IF EXISTS visible_internal_history_position;
-- 显式列名确保改写物理列时不会传导到依赖此视图的查询。
DROP VIEW context_membership_item_ids;
CREATE VIEW context_membership_item_ids AS
SELECT member.block_id,member.member_index,item.item_id,member.logical_item_ordinal,
       member.visible,member.source_kind AS source_kind,member.context_selected,member.context_ordinal
FROM item_catalog item JOIN context_membership_items member USING(item_sequence);
ALTER TABLE context_membership_items RENAME COLUMN source_kind TO source_value;
UPDATE context_membership_items SET source_value=CASE source_value
    WHEN 'canonical' THEN x'01' WHEN 'display_only' THEN x'02' ELSE source_value END;
ALTER TABLE context_membership_items ADD COLUMN source_kind TEXT GENERATED ALWAYS AS (
    CASE source_value WHEN x'01' THEN 'canonical' WHEN x'02' THEN 'display_only' ELSE source_value END
) VIRTUAL;
DROP VIEW context_membership_item_ids;
CREATE VIEW context_membership_item_ids AS
SELECT member.block_id,member.member_index,item.item_id,member.logical_item_ordinal,
       member.visible,member.source_kind,member.context_selected,member.context_ordinal
FROM item_catalog item JOIN context_membership_items member USING(item_sequence);
CREATE INDEX visible_internal_history_position ON context_membership_items(logical_item_ordinal,block_id)
WHERE visible=1 AND source_kind='display_only';

-- UNIQUE 约束已有相同列序或更长的左前缀，查询沿原约束索引定位。
DROP INDEX IF EXISTS turn_acceptances_owner_index;
DROP INDEX IF EXISTS turn_records_ingress_index;
DROP INDEX IF EXISTS turn_records_ordinal_index;
DROP INDEX IF EXISTS executions_owner_index;
DROP INDEX IF EXISTS turns_ordinal_index;
DROP INDEX IF EXISTS model_calls_owner_index;
DROP INDEX IF EXISTS turn_execution_links_owner_index;
DROP INDEX IF EXISTS execution_steers_item;

-- 范围已受限的普通正文直接由 canonical Item 提供；SQLite 保留显示坐标与长度。
UPDATE item_projections SET content=x''
WHERE length(CAST(content AS BLOB))>=128
AND item_sequence IN (
    SELECT item_sequence FROM item_catalog WHERE jsonl_length<=32768
    AND semantic_kind IN ('user_input','assistant_output','compaction_summary')
);

-- 检查点与 messages view 已分别登记唯一整数坐标。通道只持有坐标，
-- 历史查询经原权威身份解析，避免每个运行节点重复存两份长 ID。
CREATE TABLE checkpoint_channel_bindings (
    checkpoint_sequence INTEGER NOT NULL REFERENCES checkpoints(control_sequence) ON DELETE CASCADE,
    channel_name TEXT NOT NULL,
    storage_kind TEXT NOT NULL,
    value_state TEXT NOT NULL,
    channel_version TEXT,
    value_id INTEGER,
    value_session_id TEXT,
    value_thread_id TEXT,
    view_sequence INTEGER REFERENCES context_views(creation_sequence),
    updated_index INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY(checkpoint_sequence,channel_name)
) WITHOUT ROWID;
INSERT INTO checkpoint_channel_bindings
SELECT checkpoint.control_sequence,channel.channel_name,channel.storage_kind,channel.value_state,
       channel.channel_version,channel.value_id,channel.value_session_id,channel.value_thread_id,
       view.creation_sequence,
       channel.updated_index,channel.created_at
FROM checkpoint_channels channel
LEFT JOIN checkpoints checkpoint USING(checkpoint_id)
LEFT JOIN context_views view ON view.view_id=channel.context_view_id;
DROP TABLE checkpoint_channels;
CREATE INDEX checkpoint_channel_bindings_value ON checkpoint_channel_bindings(value_id) WHERE value_id IS NOT NULL;
CREATE INDEX checkpoint_channel_bindings_view ON checkpoint_channel_bindings(view_sequence) WHERE view_sequence IS NOT NULL;
CREATE VIEW checkpoint_channels AS
SELECT checkpoint.checkpoint_id,binding.channel_name,binding.storage_kind,binding.value_state,
       binding.channel_version,binding.value_id,binding.value_session_id,binding.value_thread_id,
       view.view_id AS context_view_id,binding.updated_index,binding.created_at
FROM checkpoint_channel_bindings binding
JOIN checkpoints checkpoint ON checkpoint.control_sequence=binding.checkpoint_sequence
LEFT JOIN context_views view ON view.creation_sequence=binding.view_sequence;

-- Turn 队列继续按完整冻结输入校验原 hash，准入身份从 executions 读取。
UPDATE execution_queue SET input_json=json_remove(input_json,'$.execution_binding')
WHERE execution_id IN (SELECT execution_id FROM executions WHERE execution_origin='turn');

DROP INDEX IF EXISTS item_catalog_status_index;
DROP INDEX IF EXISTS messages_role_index;
