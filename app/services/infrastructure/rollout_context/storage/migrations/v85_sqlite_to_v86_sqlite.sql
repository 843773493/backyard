-- 开轮和封存是两次提交。普通输入记录首次真实入选的请求引用。
ALTER TABLE execution_queue ADD COLUMN composer_root_assembly_id TEXT
    REFERENCES context_assemblies(assembly_id) DEFERRABLE INITIALLY DEFERRED
    CHECK (composer_root_assembly_id IS NULL OR composer_result IS 'opened');

-- 来源身份也适用于普通排队。已有协作引导沿原行保留归属和队列位置。
DROP INDEX execution_queue_dispatch_head;
DROP INDEX execution_queue_stopped_steering;
ALTER TABLE execution_queue DROP COLUMN dispatch_class;
ALTER TABLE execution_queue DROP COLUMN dispatch_steering;
ALTER TABLE execution_queue ADD COLUMN composer_source TEXT NOT NULL DEFAULT 'user'
    CHECK(composer_source IN ('user','collaboration','persistent_task')
          AND (composer_source='user' OR composer_operation_id IS NOT NULL));
UPDATE execution_queue SET composer_source='collaboration' WHERE steering_is_collaboration=1;
ALTER TABLE execution_queue DROP COLUMN steering_is_collaboration;
ALTER TABLE execution_queue ADD COLUMN dispatch_class INTEGER GENERATED ALWAYS AS (
    CASE WHEN queue_position<0 THEN -1 WHEN priority=1 THEN 2
         WHEN admitted_user=1 OR (composer_operation_id IS NOT NULL AND result_batch IS NULL
                                  AND composer_source='user') THEN 0 ELSE 1 END
) VIRTUAL;
ALTER TABLE execution_queue ADD COLUMN dispatch_steering INTEGER GENERATED ALWAYS AS (
    CASE WHEN queue_position<0 THEN -1
         WHEN phase='queued' AND result_batch IS NULL AND composer_source='user'
              AND steering_commit_id IS NOT NULL THEN 0
         WHEN phase='queued' AND composer_source<>'user' AND steering_commit_id IS NOT NULL THEN 2
         ELSE 1 END
) VIRTUAL;
ALTER TABLE execution_queue DROP COLUMN dispatch_steering_order;
ALTER TABLE execution_queue ADD COLUMN dispatch_steering_order INTEGER GENERATED ALWAYS AS (
    CASE WHEN dispatch_steering IN (0,2) THEN steering_commit_id END
) VIRTUAL;

-- 固化升级前待发项的领取顺序，仅修改尚未领取的普通位置。
WITH ordered AS MATERIALIZED (
    SELECT rowid, row_number() OVER (
        PARTITION BY checkpoint_ns ORDER BY dispatch_class,
            CASE WHEN result_batch IS NULL THEN steering_commit_id END,queue_position,admission_commit_id
    ) AS position
    FROM execution_queue WHERE phase='queued' AND dispatch_steering=1
)
UPDATE execution_queue AS queue SET queue_position=ordered.position
    FROM ordered WHERE queue.rowid=ordered.rowid;

CREATE INDEX execution_queue_stopped_steering ON execution_queue(steering_stopped_by,steering_commit_id)
    WHERE checkpoint_ns='' AND steering_stopped_by IS NOT NULL AND composer_source='user';
CREATE INDEX execution_queue_dispatch_head ON execution_queue(
    checkpoint_ns,dispatch_phase,dispatch_steering,dispatch_steering_order,queue_position,admission_commit_id
) WHERE phase<>'terminal';
CREATE INDEX execution_queue_ordinary_position ON execution_queue(checkpoint_ns,queue_position)
    WHERE phase='queued' AND dispatch_steering=1;
CREATE INDEX executions_unsettled_owner ON executions(session_id,thread_id) WHERE outcome='unknown';
