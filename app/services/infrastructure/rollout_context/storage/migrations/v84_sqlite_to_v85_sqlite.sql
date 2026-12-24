-- 同一个输入行只增加引导顺序。直接受理复用原接收提交，待发行转移使用动作提交。
ALTER TABLE execution_queue ADD COLUMN steering_commit_id INTEGER REFERENCES storage_commits(commit_id)
    CHECK(steering_commit_id IS NULL OR composer_received_commit_id IS NOT NULL);
ALTER TABLE execution_queue ADD COLUMN steering_is_collaboration INTEGER NOT NULL DEFAULT 0
    CHECK(steering_is_collaboration IN (0,1) AND (steering_is_collaboration=0 OR steering_commit_id IS NOT NULL));
ALTER TABLE execution_queue ADD COLUMN steering_stopped_by INTEGER REFERENCES storage_commits(commit_id)
    CHECK(steering_stopped_by IS NULL OR (steering_commit_id IS NOT NULL AND composer_result='withdrawn'));
CREATE UNIQUE INDEX execution_queue_steering_order ON execution_queue(steering_commit_id)
    WHERE steering_commit_id IS NOT NULL;
CREATE INDEX execution_queue_pending_steering ON execution_queue(checkpoint_ns,steering_commit_id)
    WHERE phase='queued' AND steering_commit_id IS NOT NULL AND result_batch IS NULL;
CREATE INDEX execution_queue_stopped_steering ON execution_queue(steering_stopped_by,steering_commit_id)
    WHERE checkpoint_ns='' AND steering_stopped_by IS NOT NULL AND steering_is_collaboration=0;

-- 取空闲队首时只查调度索引。真人准入位来自同一次执行准入的冻结事实。
ALTER TABLE execution_queue ADD COLUMN admitted_user INTEGER NOT NULL DEFAULT 0 CHECK(admitted_user IN (0,1));
UPDATE execution_queue SET admitted_user=1 WHERE phase<>'terminal'
    AND EXISTS (SELECT 1 FROM executions e WHERE e.execution_id=execution_queue.execution_id
                AND e.accepted_ingress_id IS NOT NULL AND e.resumed_from_execution_id IS NULL);
ALTER TABLE execution_queue ADD COLUMN dispatch_phase INTEGER GENERATED ALWAYS AS (
    CASE phase WHEN 'queued' THEN 1 ELSE 0 END
) VIRTUAL;
ALTER TABLE execution_queue ADD COLUMN dispatch_class INTEGER GENERATED ALWAYS AS (
    CASE WHEN queue_position<0 THEN -1 WHEN priority=1 THEN 2
         WHEN admitted_user=1 OR (composer_operation_id IS NOT NULL AND result_batch IS NULL
                                  AND steering_is_collaboration=0) THEN 0 ELSE 1 END
) VIRTUAL;
ALTER TABLE execution_queue ADD COLUMN dispatch_steering INTEGER GENERATED ALWAYS AS (
    CASE WHEN phase='queued' AND result_batch IS NULL AND steering_is_collaboration=0
              AND steering_commit_id IS NOT NULL THEN 0 ELSE 1 END
) VIRTUAL;
ALTER TABLE execution_queue ADD COLUMN dispatch_steering_order INTEGER GENERATED ALWAYS AS (
    CASE WHEN phase='queued' AND result_batch IS NULL THEN steering_commit_id END
) VIRTUAL;
CREATE INDEX execution_queue_dispatch_head ON execution_queue(
    checkpoint_ns,dispatch_phase,dispatch_class,dispatch_steering,dispatch_steering_order,queue_position,admission_commit_id
) WHERE phase<>'terminal';
