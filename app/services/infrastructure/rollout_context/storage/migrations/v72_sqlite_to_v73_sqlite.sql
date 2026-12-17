-- canonical 关系使用原 Item 的整数坐标；独立操作边仍由 item_relations 持有。
CREATE TABLE canonical_item_relations (
    item_sequence INTEGER NOT NULL REFERENCES item_catalog(item_sequence) ON DELETE CASCADE,
    relation_ordinal INTEGER NOT NULL CHECK(relation_ordinal>=0),
    relation TEXT NOT NULL CHECK(relation IN ('derived_from','replaces')),
    target_ref TEXT NOT NULL CHECK(json_extract(target_ref,'$.relation') IS relation),
    PRIMARY KEY(item_sequence,relation_ordinal)
) WITHOUT ROWID;

INSERT INTO canonical_item_relations
SELECT (SELECT item_sequence FROM item_catalog WHERE item_id=old.canonical_item_id),
       old.canonical_relation_ordinal,old.relation,old.target_ref
FROM item_relations old WHERE old.canonical_item_id IS NOT NULL;

CREATE INDEX canonical_relation_replaces_call
ON canonical_item_relations(json_extract(target_ref,'$.target_model_call_id'),item_sequence)
WHERE relation='replaces' AND json_extract(target_ref,'$.target_kind')='projection_message';
CREATE INDEX canonical_relation_replaces_message
ON canonical_item_relations(json_extract(target_ref,'$.target_id'),item_sequence)
WHERE relation='replaces' AND json_extract(target_ref,'$.target_kind')='projection_message';
CREATE INDEX canonical_relation_replaces_item
ON canonical_item_relations(item_sequence)
WHERE relation='replaces' AND json_extract(target_ref,'$.target_kind')='canonical_item';

ALTER TABLE item_relations RENAME TO rollout_old_item_relations;
CREATE TABLE item_relations (
    relation_id TEXT PRIMARY KEY,
    relation TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    attempt INTEGER,
    supersedes_relation_id TEXT,
    replay_input INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(relation,source_ref,target_ref,attempt)
);
INSERT INTO item_relations
SELECT relation_id,relation,source_ref,target_ref,attempt,supersedes_relation_id,replay_input,created_at
FROM rollout_old_item_relations WHERE canonical_item_id IS NULL;
DROP TABLE rollout_old_item_relations;

-- 摘要的逐条原文来源已由上面的有序索引定位，目录投影仅保留展示所需的替代关系。
UPDATE item_catalog AS item
SET projection_manifest_json=json_set(projection_manifest_json,'$.provenance_relations',(
    SELECT json_group_array(json(ref.value)) FROM json_each(item.projection_manifest_json,'$.provenance_relations') ref
    WHERE ref.value->>'relation'='replaces'
))
WHERE semantic_kind='compaction_summary'
    AND json_array_length(projection_manifest_json,'$.provenance_relations')>0;
