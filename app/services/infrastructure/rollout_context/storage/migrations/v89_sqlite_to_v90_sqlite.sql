-- 已有显式选择仍是合法例外。旧回执不推断接收结果。
ALTER TABLE model_calls ADD COLUMN provider_received INTEGER CHECK(provider_received IN (0,1));
CREATE INDEX context_assembly_frozen_view ON context_assemblies(snapshot_view_id,seal_sequence);
CREATE TABLE context_assembly_ranges (
    seal_sequence INTEGER NOT NULL REFERENCES context_assemblies(seal_sequence) ON DELETE CASCADE,
    plan_ordinal INTEGER NOT NULL CHECK(plan_ordinal>=0),
    context_start INTEGER NOT NULL CHECK(context_start>=0),
    member_count INTEGER NOT NULL CHECK(member_count>0),
    run_length INTEGER NOT NULL CHECK(run_length>0 AND member_count%run_length=0),
    gap_length INTEGER NOT NULL CHECK(gap_length>=0 AND (gap_length=0)=(member_count=run_length)),
    PRIMARY KEY(seal_sequence,plan_ordinal)
) WITHOUT ROWID, STRICT;

-- 原地退役和 Fork 的裁剪都通过清单退役发布，不依赖先删除父请求。
CREATE TRIGGER release_retired_selection_ranges AFTER UPDATE OF replay_retired_at ON context_assemblies
WHEN NEW.replay_retired_at IS NOT NULL BEGIN
    DELETE FROM context_assembly_ranges WHERE seal_sequence=OLD.seal_sequence;
END;

DROP VIEW context_assembly_selections;
CREATE VIEW context_assembly_explicit_selections AS
SELECT assembly.assembly_id, u.plan_ordinal, d.ref_type, d.ref_id, d.ref_thread_id, u.included, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, u.detail_ref, k.contribution_id, u.source_cut_position_kind, u.source_cut_item_id, d.ref_item_sequence
FROM context_assemblies assembly JOIN context_assembly_selection_uses u USING(seal_sequence)
JOIN context_assembly_selection_descriptions d USING(description_id)
LEFT JOIN context_assembly_contribution_keys k USING(contribution_key);

-- 区间按已核验的视图坐标选取。正向展开与反查共用同一规则，调用方限定冻结视图的块。
CREATE VIEW context_assembly_range_members AS
SELECT r.seal_sequence,m.block_id,m.item_sequence,
       r.plan_ordinal+(m.context_ordinal-r.context_start)
         -(m.context_ordinal-r.context_start)/(r.run_length+r.gap_length)*r.gap_length AS plan_ordinal
FROM context_assembly_ranges r JOIN context_membership_items m
  ON m.context_ordinal>=r.context_start
 AND m.context_ordinal<r.context_start+r.member_count+(r.member_count/r.run_length-1)*r.gap_length
 AND (m.context_ordinal-r.context_start)%(r.run_length+r.gap_length)<r.run_length
WHERE m.visible=1 AND m.context_selected=1 AND m.source_kind='canonical';

-- 在原冻结视图上按选择坐标恢复普通成员，省略、非本地、特殊保护和来源另存。
CREATE VIEW context_assembly_selections AS
SELECT * FROM context_assembly_explicit_selections
UNION ALL
SELECT a.assembly_id,m.plan_ordinal,
       'canonical_item',i.item_id,a.thread_id,1,i.source_revision,i.payload_length,NULL,
       'internal','public','available','none',NULL,NULL,NULL,NULL,i.item_sequence
FROM context_assemblies a
CROSS JOIN context_view_item_blocks b ON b.view_id=a.snapshot_view_id
CROSS JOIN context_assembly_range_members m ON m.seal_sequence=a.seal_sequence AND m.block_id=b.block_id
CROSS JOIN item_catalog i USING(item_sequence);

CREATE TRIGGER context_assembly_selections_insert INSTEAD OF INSERT ON context_assembly_selections BEGIN
    SELECT RAISE(ABORT,'duplicate assembly selection identity') WHERE EXISTS (
        SELECT 1 FROM context_assembly_selection_descriptions d
        CROSS JOIN context_assembly_selection_uses u USING(description_id)
        WHERE d.ref_type=NEW.ref_type AND d.ref_id=NEW.ref_id AND d.ref_thread_id=NEW.ref_thread_id
            AND u.seal_sequence=(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=NEW.assembly_id)
    );
    SELECT RAISE(ABORT,'invalid assembly selection source cut')
    WHERE NEW.source_cut_position_kind IS NOT NULL AND NEW.ref_type<>'request_only';
    INSERT INTO context_assembly_selection_descriptions(ref_type, ref_id, ref_thread_id, source_revision, content_length, content_hash, visibility, protection, availability, base_delta_role, ref_item_sequence)
    SELECT NEW.ref_type, NEW.ref_id, NEW.ref_thread_id, NEW.source_revision, NEW.content_length, NEW.content_hash, NEW.visibility, NEW.protection, NEW.availability, NEW.base_delta_role, NEW.ref_item_sequence
    WHERE NOT EXISTS (SELECT 1 FROM context_assembly_selection_descriptions d WHERE (d.ref_type, d.ref_id, d.ref_thread_id, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, d.ref_item_sequence) IS (NEW.ref_type, NEW.ref_id, NEW.ref_thread_id, NEW.source_revision, NEW.content_length, NEW.content_hash, NEW.visibility, NEW.protection, NEW.availability, NEW.base_delta_role, NEW.ref_item_sequence));
    INSERT INTO context_assembly_contribution_keys(contribution_id)
    SELECT NEW.contribution_id WHERE NEW.contribution_id IS NOT NULL
    ON CONFLICT(contribution_id) DO NOTHING;
    INSERT INTO context_assembly_selection_uses(seal_sequence, plan_ordinal, included, detail_ref, contribution_key, source_cut_position_kind, source_cut_item_id, description_id)
    VALUES ((SELECT seal_sequence FROM context_assemblies WHERE assembly_id=NEW.assembly_id), NEW.plan_ordinal, NEW.included, NEW.detail_ref,
            (SELECT contribution_key FROM context_assembly_contribution_keys WHERE contribution_id=NEW.contribution_id),
            NEW.source_cut_position_kind, NEW.source_cut_item_id, (SELECT d.description_id FROM context_assembly_selection_descriptions d WHERE (d.ref_type, d.ref_id, d.ref_thread_id, d.source_revision, d.content_length, d.content_hash, d.visibility, d.protection, d.availability, d.base_delta_role, d.ref_item_sequence) IS (NEW.ref_type, NEW.ref_id, NEW.ref_thread_id, NEW.source_revision, NEW.content_length, NEW.content_hash, NEW.visibility, NEW.protection, NEW.availability, NEW.base_delta_role, NEW.ref_item_sequence)));
END;

CREATE TRIGGER context_assembly_selections_release_detail INSTEAD OF UPDATE OF detail_ref ON context_assembly_selections
BEGIN
    SELECT RAISE(ABORT,'assembly selection detail can only be released') WHERE NEW.detail_ref IS NOT NULL;
    UPDATE context_assembly_selection_uses SET detail_ref=NULL
    WHERE seal_sequence=(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=OLD.assembly_id)
      AND plan_ordinal=OLD.plan_ordinal;
END;

-- 普通追加只发布新块和新页。改动已有的不可变内容时，本连接的范围证明也必须作废。
ALTER TABLE database_meta ADD COLUMN selection_revision INTEGER NOT NULL DEFAULT 0;
CREATE TRIGGER invalidate_selection_context_membership_items_update AFTER UPDATE ON context_membership_items
WHEN EXISTS (SELECT 1 FROM context_block_page_entries WHERE block_id=OLD.block_id)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_membership_items_delete AFTER DELETE ON context_membership_items
WHEN EXISTS (SELECT 1 FROM context_block_page_entries WHERE block_id=OLD.block_id)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_membership_items_insert AFTER INSERT ON context_membership_items
WHEN EXISTS (SELECT 1 FROM context_block_page_entries WHERE block_id=NEW.block_id)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_block_page_entries_update AFTER UPDATE OF page_id,block_ordinal,block_id ON context_block_page_entries
WHEN EXISTS (SELECT 1 FROM context_block_page_refs WHERE page_id=OLD.page_id)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_block_page_entries_delete AFTER DELETE ON context_block_page_entries
WHEN EXISTS (SELECT 1 FROM context_block_page_refs WHERE page_id=OLD.page_id)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_block_page_entries_insert AFTER INSERT ON context_block_page_entries
WHEN EXISTS (SELECT 1 FROM context_block_page_refs WHERE page_id=NEW.page_id)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_block_page_refs_update AFTER UPDATE OF directory_id,page_ordinal,page_id,owner_set ON context_block_page_refs
WHEN OLD.directory_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM context_block_sets sets CROSS JOIN context_views view ON view.block_set_sequence=sets.set_sequence
    CROSS JOIN context_assemblies a ON a.snapshot_view_id=view.view_id
    CROSS JOIN context_assembly_ranges ranges USING(seal_sequence)
    WHERE sets.directory_id=OLD.directory_id AND sets.prefix_end>OLD.page_ordinal
)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_block_page_refs_delete AFTER DELETE ON context_block_page_refs
WHEN OLD.directory_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM context_block_sets sets CROSS JOIN context_views view ON view.block_set_sequence=sets.set_sequence
    CROSS JOIN context_assemblies a ON a.snapshot_view_id=view.view_id
    CROSS JOIN context_assembly_ranges ranges USING(seal_sequence)
    WHERE sets.directory_id=OLD.directory_id AND sets.prefix_end>OLD.page_ordinal
)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_context_block_page_refs_insert AFTER INSERT ON context_block_page_refs
WHEN NEW.directory_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM context_block_sets sets CROSS JOIN context_views view ON view.block_set_sequence=sets.set_sequence
    CROSS JOIN context_assemblies a ON a.snapshot_view_id=view.view_id
    CROSS JOIN context_assembly_ranges ranges USING(seal_sequence)
    WHERE sets.directory_id=NEW.directory_id AND sets.prefix_end>NEW.page_ordinal
)
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_item_catalog_update AFTER UPDATE OF item_id,item_sequence,semantic_kind,payload_kind,status,turn_scope,source_revision,payload_length,jsonl_offset,jsonl_length,projection_manifest_json ON item_catalog
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
CREATE TRIGGER invalidate_selection_item_catalog_delete AFTER DELETE ON item_catalog
BEGIN
    UPDATE database_meta SET selection_revision=selection_revision+1;
END;
