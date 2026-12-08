ALTER TABLE checkpoints ADD COLUMN rewind_base_control_sequence INTEGER;
ALTER TABLE context_view_item_blocks ADD COLUMN rewind_root_headers_json TEXT;
ALTER TABLE context_view_item_blocks ADD COLUMN rewind_root_headers_control_sequence INTEGER;
DROP INDEX checkpoint_commit_index;
CREATE INDEX checkpoint_commit_index ON checkpoints(checkpoint_ns,commit_id DESC);
CREATE INDEX checkpoints_active_parent
    ON checkpoints(parent_checkpoint_id,checkpoint_ns) WHERE status='active';
