-- v30 只提交一个精确子 Thread。新收尾游标据原回执是否完成落在 0 或 1。
INSERT INTO thread_delete_operations(
    gateway_id, actor, operation_id, thread_id, expected_session_revision, expected_thread_revision,
    impact_tree_json, state, receipt_revision, committed_revision, cleanup_index, resources_drained,
    error_code, error_detail
)
SELECT receipt.gateway_id, receipt.actor, receipt.operation_id, receipt.thread_id,
       receipt.expected_session_revision, receipt.expected_thread_revision,
       CASE WHEN receipt.state='rejected' THEN '[]'
            ELSE json_array(json_object('thread_id', receipt.thread_id, 'parent_thread_id', NULL,
                                        'title', coalesce(nullif(target.display_title, ''), receipt.thread_id)))
       END,
       receipt.state, receipt.receipt_revision, receipt.committed_revision, receipt.state='completed',
       receipt.resources_drained, receipt.error_code, receipt.error_detail
FROM prior_thread_delete_operations AS receipt
LEFT JOIN thread_catalog AS target ON target.thread_id=receipt.thread_id;

DROP TABLE prior_thread_delete_operations;
