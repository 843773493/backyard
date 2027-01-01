ALTER TABLE nodes ADD COLUMN sibling_position INTEGER;
ALTER TABLE nodes ADD COLUMN manual_children INTEGER NOT NULL DEFAULT 0 CHECK (manual_children IN (0,1));
ALTER TABLE catalog_metadata ADD COLUMN manual_children INTEGER NOT NULL DEFAULT 0 CHECK (manual_children IN (0,1));
CREATE INDEX idx_nodes_position ON nodes(parent_node_id, sibling_position);
