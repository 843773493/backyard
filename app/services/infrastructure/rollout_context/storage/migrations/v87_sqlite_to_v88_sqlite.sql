-- 显式来源版本属于来源 owner。普通 Item 的身份只由归属、ID 和序号确定。
DROP INDEX IF EXISTS item_catalog_runtime_state_locator;
ALTER TABLE item_catalog DROP COLUMN source_revision;
ALTER TABLE item_catalog DROP COLUMN content_hash;
ALTER TABLE item_catalog RENAME COLUMN source_revision_override TO source_revision;
UPDATE database_meta SET rollout_format_version=5 WHERE singleton_id=1;

-- 已采用的资源版本沿原选集与共享正文双向定位，不复制每次请求的正文。
CREATE INDEX source_selection_revision ON context_assembly_selection_descriptions(ref_thread_id,source_revision)
WHERE ref_type='request_only' AND availability='available';
CREATE INDEX resource_payload_revision ON context_plan_details(thread_id,source_revision,session_id,checkpoint_ns)
WHERE detail_kind='resource_activation_payload';
