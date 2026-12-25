ALTER TABLE persistent_tasks ADD COLUMN keep_visible INTEGER NOT NULL DEFAULT 0 CHECK(keep_visible IN (0, 1));
CREATE INDEX persistent_task_management_order ON persistent_tasks(workspace_id, created_at, task_id)
WHERE retired_at IS NULL;
