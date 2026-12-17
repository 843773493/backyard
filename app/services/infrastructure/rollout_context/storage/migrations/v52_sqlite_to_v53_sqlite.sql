-- 已退役运行态仍保留历史坐标及 canonical 消息选集。
ALTER TABLE checkpoints ADD COLUMN runtime_retired INTEGER NOT NULL DEFAULT 0 CHECK(runtime_retired IN (0,1));

CREATE INDEX checkpoints_unretired_runtime ON checkpoints(checkpoint_ns,commit_id)
WHERE runtime_retired=0 AND status='active' AND checkpoint_kind='normal';
