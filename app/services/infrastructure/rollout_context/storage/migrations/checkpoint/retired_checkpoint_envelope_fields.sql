-- 只处理已退休的图状态。保留 Delta 计数器、授权绑定及 Fork lineage。
metadata_json=json_remove(metadata_json,'$.backyard_graph_execution',
    '$.backyard_graph_recovery_shape','$.backyard_graph_recovery_extensions',
    '$.backyard_job_id','$.backyard_session_id','$.ls_integration','$.lc_agent_name','$.ls_provider'),
    checkpoint_json=json_remove(checkpoint_json,'$.id','$.v','$.ts'),
    versions_seen_hash='',pending_sends_hash=''
