-- 只索引还可采用的候选及还会阻止前序回收的生成依赖。
CREATE INDEX IF NOT EXISTS context_compaction_ready
ON context_compaction_candidates(checkpoint_ns,apply_on_next_request,created_at)
WHERE result_detail_ref IS NOT NULL AND applied_view_id IS NULL AND discarded_reason IS NULL;

CREATE INDEX IF NOT EXISTS context_compaction_ready_capacity
ON context_compaction_candidates(checkpoint_ns,apply_on_next_request,created_at)
WHERE result_detail_ref IS NOT NULL AND applied_view_id IS NULL AND discarded_reason IS NULL
  AND apply_on_next_request=0 AND candidate_id NOT GLOB 'compaction-idle-*';

CREATE INDEX IF NOT EXISTS context_compaction_pending_predecessor
ON context_compaction_candidates(predecessor_result_detail_ref)
WHERE result_detail_ref IS NULL AND discarded_reason IS NULL AND predecessor_result_detail_ref IS NOT NULL;

CREATE INDEX IF NOT EXISTS context_compaction_applied_summary
ON context_compaction_candidates(applied_summary_item_id,checkpoint_ns)
WHERE applied_summary_item_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS context_compaction_latest_manual
ON context_compaction_candidates(checkpoint_ns,created_at)
WHERE apply_on_next_request=1;

CREATE INDEX IF NOT EXISTS context_compaction_latest_idle
ON context_compaction_candidates(checkpoint_ns,created_at)
WHERE candidate_id GLOB 'compaction-idle-*';
