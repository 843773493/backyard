-- 消息由已提交的原文坐标定位，工具配对只引用真实消息序号。
ALTER TABLE messages DROP COLUMN content_length;
ALTER TABLE messages DROP COLUMN content_hash;
ALTER TABLE tool_calls DROP COLUMN argument_length;
ALTER TABLE tool_calls DROP COLUMN argument_hash;
ALTER TABLE tool_calls DROP COLUMN result_length;
ALTER TABLE tool_calls DROP COLUMN result_hash;

-- 保留已承诺的摘要及 assembly 行号。普通请求只在采用事务绑定创建键和派发身份。
CREATE TEMP TABLE rollout_exact_hashes AS
SELECT assembly_id,plan_hash,request_hash FROM context_assemblies;
CREATE UNIQUE INDEX rollout_exact_identity ON rollout_exact_hashes(assembly_id);
ALTER TABLE context_assemblies DROP COLUMN plan_hash;
ALTER TABLE context_assemblies DROP COLUMN request_hash;
ALTER TABLE context_assemblies ADD COLUMN plan_hash TEXT;
ALTER TABLE context_assemblies ADD COLUMN request_hash TEXT;
UPDATE context_assemblies AS assembly SET plan_hash=old.plan_hash,request_hash=old.request_hash
FROM rollout_exact_hashes old WHERE old.assembly_id=assembly.assembly_id;
DROP TABLE rollout_exact_hashes;

ALTER TABLE context_plans RENAME TO rollout_old_plans;
CREATE TABLE context_plans (
    session_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    plan_id TEXT NOT NULL CHECK(length(plan_id)>0),
    plan_creation_idempotency_key TEXT NOT NULL CHECK(length(plan_creation_idempotency_key)>0),
    creation_hash TEXT,
    draft_hash TEXT,
    revision INTEGER NOT NULL CHECK(revision>=0),
    plan_state TEXT NOT NULL CHECK(plan_state IN ('unsealed','sealed')),
    assembly_id TEXT,
    seal_idempotency_key TEXT,
    seal_hash TEXT,
    seal_input_hash TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    creation_manifest BLOB,
    draft_manifest BLOB,
    PRIMARY KEY(session_id,thread_id,plan_id),
    UNIQUE(session_id,thread_id,plan_creation_idempotency_key),
    UNIQUE(session_id,thread_id,assembly_id),
    CHECK((plan_state='unsealed' AND assembly_id IS NULL AND seal_idempotency_key IS NULL)
       OR (plan_state='sealed' AND coalesce(length(assembly_id),0)>0 AND coalesce(length(seal_idempotency_key),0)>0)),
    CHECK((plan_state='sealed' AND revision=0 AND draft_manifest IS NULL AND creation_manifest IS NULL
           AND creation_hash IS NULL AND draft_hash IS NULL AND seal_hash IS NULL AND seal_input_hash IS NULL)
       OR (typeof(creation_manifest)='blob' AND typeof(draft_manifest)='blob'
           AND coalesce(length(creation_hash),0)>0 AND coalesce(length(draft_hash),0)>0
           AND ((plan_state='unsealed' AND seal_hash IS NULL AND seal_input_hash IS NULL)
             OR (plan_state='sealed' AND coalesce(length(seal_hash),0)>0 AND coalesce(length(seal_input_hash),0)>0))))
);
INSERT INTO context_plans SELECT session_id,thread_id,plan_id,plan_creation_idempotency_key,
    creation_hash,draft_hash,revision,plan_state,assembly_id,seal_idempotency_key,seal_hash,
    seal_input_hash,created_at,updated_at,creation_manifest,draft_manifest FROM rollout_old_plans;
DROP TABLE rollout_old_plans;
