-- 前缀选点：从有效成员、候选 view 和真实分支查找，不枚举无关分支。
CREATE INDEX IF NOT EXISTS checkpoint_view_namespace_commit
    ON checkpoints(view_id,checkpoint_ns,commit_id DESC);
CREATE INDEX IF NOT EXISTS checkpoint_branch_namespace
    ON checkpoints(branch_id,checkpoint_ns);
CREATE INDEX IF NOT EXISTS execution_steers_item
    ON execution_steers(item_id);
CREATE INDEX IF NOT EXISTS turn_execution_links_execution
    ON turn_execution_links(execution_id);
CREATE INDEX IF NOT EXISTS context_plans_assembly
    ON context_assemblies(execution_id);
