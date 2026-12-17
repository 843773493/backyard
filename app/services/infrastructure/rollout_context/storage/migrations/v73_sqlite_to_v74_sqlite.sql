-- 每个 view 保存一个紧凑祖先跳点，原 parent 仍是权威边。
ALTER TABLE context_views ADD COLUMN lineage_depth INTEGER NOT NULL DEFAULT 0;
ALTER TABLE context_views ADD COLUMN lineage_skip_sequence INTEGER;
DROP TABLE context_view_jumps;
