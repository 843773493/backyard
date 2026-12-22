-- 原始 ID 只接受消息类事件。逐片事件通过携带偏移的传输游标直接用主键定位。
DROP INDEX trace_event_identity;
CREATE INDEX trace_event_identity ON trace_events(event_id) WHERE is_message=1;
DROP INDEX trace_messages;
DROP INDEX trace_job_events;
DROP INDEX trace_message_jobs;
DROP INDEX trace_job_lifecycle;
CREATE INDEX trace_job_starts ON trace_events(job_id, start) WHERE event_type='job_started';
