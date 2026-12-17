-- 规范文本的字节、摘要和 CAS 不变，SQLite 仅保存压缩后的清单。
ALTER TABLE context_plans ADD COLUMN creation_manifest BLOB NOT NULL DEFAULT X''
    CHECK (typeof(creation_manifest) = 'blob');
ALTER TABLE context_plans ADD COLUMN draft_manifest BLOB NOT NULL DEFAULT X''
    CHECK (typeof(draft_manifest) = 'blob');

-- retire-legacy-columns
ALTER TABLE context_plans DROP COLUMN creation_json;
ALTER TABLE context_plans DROP COLUMN draft_json;
