-- 保留通知的独立保护证据和各来源显式给出的版本，不从本地位置推测跨来源正文。
UPDATE context_assembly_selection_descriptions AS ref
SET source_revision=CASE WHEN source_revision IS 'canonical:'||ref_id||':'||content_hash
                         THEN NULL ELSE source_revision END,
    content_hash=(SELECT offsets.protected_hash FROM item_catalog item
                  JOIN rollout_offsets offsets ON offsets.old_offset=item.jsonl_offset
                  WHERE item.item_sequence=ref.ref_item_sequence AND item.item_id=ref.ref_id
                    AND item.content_hash=ref.content_hash)
WHERE ref.ref_type='canonical_item';
CREATE TEMP TABLE protected_notice_hashes AS
SELECT item_id,protected_hash AS content_hash FROM item_catalog
JOIN rollout_offsets ON old_offset=jsonl_offset WHERE protected_hash IS NOT NULL;
UPDATE messages SET (jsonl_offset,jsonl_length)=(
    SELECT new_offset,new_length FROM rollout_offsets
    WHERE old_offset=jsonl_offset AND old_length=jsonl_length AND old_length>0
);
UPDATE item_catalog SET (jsonl_offset,jsonl_length)=(
    SELECT new_offset,new_length FROM rollout_offsets WHERE old_offset=jsonl_offset
);
UPDATE storage_commits SET
    jsonl_start_offset=(SELECT new_offset FROM rollout_offsets WHERE old_offset=jsonl_start_offset),
    jsonl_end_offset=(SELECT new_offset FROM rollout_offsets WHERE old_offset=jsonl_end_offset);
UPDATE fork_materializations SET
    rollback_jsonl_offset=(SELECT new_offset FROM rollout_offsets WHERE old_offset=rollback_jsonl_offset);
UPDATE database_meta SET
    committed_jsonl_offset=(SELECT new_offset FROM rollout_offsets WHERE old_offset=committed_jsonl_offset);
DROP TABLE rollout_offsets;
