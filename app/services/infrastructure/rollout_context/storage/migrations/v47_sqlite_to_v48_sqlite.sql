-- 完整引用、遗漏原因和 overlay 明细已在同次事务的封存清单中。
DROP TABLE assembly_item_refs;
ALTER TABLE context_assembly_selections DROP COLUMN selection_kind;
ALTER TABLE context_assembly_selections DROP COLUMN omission_reason;
ALTER TABLE context_assembly_selections DROP COLUMN loss_json;
ALTER TABLE context_assembly_selections DROP COLUMN source_overlay_epoch;
ALTER TABLE context_assembly_selections DROP COLUMN overlay_from_revision;
ALTER TABLE context_assembly_selections DROP COLUMN overlay_to_revision;
ALTER TABLE context_assembly_selections DROP COLUMN overlay_diff_hash;
ALTER TABLE context_assembly_selections DROP COLUMN contribution_ordinal;

-- (view_id, logical_turn_ordinal) 由表的唯一约束直接索引。
DROP INDEX context_view_turns_ordinal_index;
