-- 只有显式来源版本才单独存储。默认版本继续通过原列读取。
DROP INDEX IF EXISTS item_catalog_runtime_state_locator;
ALTER TABLE item_catalog ADD COLUMN source_revision_override TEXT;
UPDATE item_catalog SET source_revision_override=source_revision
WHERE source_revision IS NOT 'canonical:'||item_id||':'||content_hash;
ALTER TABLE item_catalog DROP COLUMN source_revision;
ALTER TABLE item_catalog ADD COLUMN source_revision TEXT GENERATED ALWAYS AS (
    COALESCE(source_revision_override,'canonical:'||item_id||':'||content_hash)
) VIRTUAL;

-- 只清理有封存记录的回执。请求退役后无需再复用派发预检坐标。
UPDATE storage_commits AS receipt
SET metadata_json=CASE WHEN archive.replay_retired_at IS NOT NULL
    THEN json_remove(receipt.metadata_json,'$.session_id','$.thread_id','$.assembly_id',
                     '$.plan_hash','$.request_hash','$.provider_preflight_tail')
    ELSE json_remove(receipt.metadata_json,'$.session_id','$.thread_id','$.assembly_id',
                     '$.plan_hash','$.request_hash')
END
FROM context_assemblies AS archive
WHERE receipt.commit_kind='assembly_sealed' AND receipt.subject_id=archive.assembly_id;
