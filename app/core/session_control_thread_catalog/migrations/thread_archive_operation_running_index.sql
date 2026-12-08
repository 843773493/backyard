CREATE UNIQUE INDEX idx_thread_archive_operation_running
ON thread_archive_operations(thread_id) WHERE state = 'running'
