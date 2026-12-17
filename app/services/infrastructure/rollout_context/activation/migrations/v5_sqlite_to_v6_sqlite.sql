-- 每个封存至多绑定一个 activation。封存行保存关联，省去重复的封存与 owner 键。
ALTER TABLE context_assemblies ADD COLUMN activation_snapshot_id TEXT;
UPDATE context_assemblies AS assembly
SET activation_snapshot_id=binding.activation_snapshot_id
FROM resource_activation_assembly_bindings binding WHERE binding.assembly_id=assembly.assembly_id;
DROP TABLE resource_activation_assembly_bindings;
CREATE VIEW resource_activation_assembly_bindings AS
SELECT assembly_id,session_id,thread_id,activation_snapshot_id FROM context_assemblies
WHERE activation_snapshot_id IS NOT NULL;
-- 只有历史工具发现会脱离 snapshot owner 查单个资源；其余读取沿 snapshot 主键定位。
DROP INDEX resource_activation_bindings_resource_index;
CREATE INDEX resource_activation_definition_source
ON resource_activation_bindings(activation_snapshot_id,resource_id,revision)
WHERE resource_kind='mcp_tool_catalog' AND facet='definition';
DROP TRIGGER resource_activation_snapshot_admission;

-- 每次捕获保留独立身份，相同的冻结策略与资源摘要共用一行。
CREATE TABLE resource_activation_snapshot_facts (
    facts_id INTEGER PRIMARY KEY,
    activation_policy_revision TEXT NOT NULL CHECK(length(activation_policy_revision)>0),
    activation_policy_hash TEXT NOT NULL,
    activation_policy_json TEXT NOT NULL CHECK(json_valid(activation_policy_json)),
    registry_generation INTEGER NOT NULL CHECK(registry_generation>=0),
    bindings_hash TEXT NOT NULL,
    activation_provenance_hash TEXT NOT NULL,
    binding_count INTEGER NOT NULL CHECK(binding_count>=0),
    lineage_manifest_digest TEXT NOT NULL,
    UNIQUE(activation_policy_revision,activation_policy_hash,activation_policy_json,registry_generation,
           bindings_hash,activation_provenance_hash,binding_count,lineage_manifest_digest)
);
INSERT INTO resource_activation_snapshot_facts(
    activation_policy_revision,activation_policy_hash,activation_policy_json,registry_generation,
    bindings_hash,activation_provenance_hash,binding_count,lineage_manifest_digest)
SELECT DISTINCT activation_policy_revision,activation_policy_hash,activation_policy_json,registry_generation,
    bindings_hash,activation_provenance_hash,binding_count,lineage_manifest_digest
FROM resource_activation_snapshots;
ALTER TABLE resource_activation_snapshots ADD COLUMN facts_id INTEGER REFERENCES resource_activation_snapshot_facts(facts_id);
UPDATE resource_activation_snapshots AS snapshot
SET facts_id=facts.facts_id FROM resource_activation_snapshot_facts facts
WHERE (snapshot.activation_policy_revision,snapshot.activation_policy_hash,snapshot.activation_policy_json,
       snapshot.registry_generation,snapshot.bindings_hash,snapshot.activation_provenance_hash,
       snapshot.binding_count,snapshot.lineage_manifest_digest)=
      (facts.activation_policy_revision,facts.activation_policy_hash,facts.activation_policy_json,
       facts.registry_generation,facts.bindings_hash,facts.activation_provenance_hash,
       facts.binding_count,facts.lineage_manifest_digest);
ALTER TABLE resource_activation_snapshots DROP COLUMN activation_policy_revision;
ALTER TABLE resource_activation_snapshots DROP COLUMN activation_policy_hash;
ALTER TABLE resource_activation_snapshots DROP COLUMN activation_policy_json;
ALTER TABLE resource_activation_snapshots DROP COLUMN registry_generation;
ALTER TABLE resource_activation_snapshots DROP COLUMN bindings_hash;
ALTER TABLE resource_activation_snapshots DROP COLUMN activation_provenance_hash;
ALTER TABLE resource_activation_snapshots DROP COLUMN binding_count;
ALTER TABLE resource_activation_snapshots DROP COLUMN lineage_manifest_digest;
CREATE VIEW resource_activation_snapshot_headers AS
SELECT snapshot.*,facts.activation_policy_revision,facts.activation_policy_hash,facts.activation_policy_json,
       facts.registry_generation,facts.bindings_hash,facts.activation_provenance_hash,facts.binding_count,
       facts.lineage_manifest_digest
FROM resource_activation_snapshots snapshot JOIN resource_activation_snapshot_facts facts USING(facts_id);
CREATE TRIGGER resource_activation_snapshot_admission BEFORE INSERT ON resource_activation_snapshots
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM executions e
        WHERE e.session_id=NEW.session_id AND e.thread_id=NEW.thread_id
          AND e.execution_id=NEW.execution_id AND e.turn_id IS NEW.turn_id
    ) THEN RAISE(ABORT,'resource-activation-snapshot-conflict: execution admission mismatch') END;
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM resource_activation_snapshot_facts WHERE facts_id=NEW.facts_id
    ) THEN RAISE(ABORT,'resource-activation-snapshot-conflict: snapshot facts missing') END;
    SELECT CASE WHEN NEW.snapshot_kind='model_call' AND NOT EXISTS (
        SELECT 1 FROM resource_activation_snapshot_headers p
        JOIN resource_activation_snapshot_facts facts
        ON (facts.activation_policy_revision,facts.activation_policy_hash,facts.activation_policy_json)=
           (p.activation_policy_revision,p.activation_policy_hash,p.activation_policy_json)
        WHERE p.session_id=NEW.session_id AND p.thread_id=NEW.thread_id
          AND p.activation_snapshot_id=NEW.parent_execution_snapshot_id
          AND p.snapshot_kind='execution' AND p.execution_id=NEW.execution_id
          AND p.turn_id IS NEW.turn_id AND facts.facts_id=NEW.facts_id
    ) THEN RAISE(ABORT,'resource-activation-snapshot-conflict: parent execution mismatch') END;
END;

UPDATE resource_activation_schema_state SET activation_schema_version=6 WHERE singleton_id=1;
