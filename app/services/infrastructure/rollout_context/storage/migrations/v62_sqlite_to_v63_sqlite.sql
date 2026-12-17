-- 查询封存归属和来源范围只查标量，无需读取压缩 payload。
ALTER TABLE context_assemblies ADD COLUMN snapshot_selection_policy TEXT NOT NULL DEFAULT 'active_view';
ALTER TABLE context_assemblies ADD COLUMN snapshot_view_id TEXT;


-- 直接定位稀疏的内部活动，普通对话成员不进入该索引。
CREATE INDEX visible_internal_history_position
ON context_membership_items(logical_item_ordinal,block_id)
WHERE visible=1 AND source_kind='display_only';
