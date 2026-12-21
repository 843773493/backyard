"""旧资源激活保留身份和摘要，释放无恢复消费者的冻结正文。"""

from __future__ import annotations

import sqlite3

from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    pending_skill_selections,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
)

# 持有原 rollout 写锁才发布退役。父 activation 和同 Turn retry 所借的正文沿原引用追溯。
_CANDIDATES = """
SELECT snapshot.session_id,snapshot.thread_id,snapshot.activation_snapshot_id
FROM resource_activation_snapshots snapshot
JOIN executions execution USING(session_id,thread_id,execution_id)
WHERE snapshot.payload_retired=0 AND execution.outcome<>'unknown'
AND NOT EXISTS (SELECT 1 FROM executions WHERE outcome='unknown')
AND NOT EXISTS (SELECT 1 FROM execution_queue_pause)
AND NOT EXISTS (SELECT 1 FROM context_epoch_transitions WHERE status='pending')
AND NOT EXISTS (SELECT 1 FROM fork_materializations WHERE status IN ('prepared','target_committed'))
AND NOT EXISTS (SELECT 1 FROM retention_refs WHERE status='active')
"""

_RETAINED = f"""
WITH RECURSIVE
protected(snapshot_id) AS (
    SELECT activation_snapshot_id FROM context_assemblies
    WHERE replay_retired_at IS NULL AND activation_snapshot_id IS NOT NULL
    UNION
    SELECT activation_snapshot_id FROM resource_activation_snapshots
    WHERE turn_id IN (
        SELECT view.head_turn_id FROM branches branch
        JOIN context_views view ON view.view_id=branch.head_view_id
        WHERE branch.status='active'
    )
),
dependencies(snapshot_id,dependency_id) AS (
    SELECT activation_snapshot_id,parent_execution_snapshot_id FROM resource_activation_snapshots
    WHERE payload_retired=0 AND parent_execution_snapshot_id IS NOT NULL
    UNION
    SELECT activation_snapshot_id,json_extract(detail_ref,'$.assembly_id') FROM resource_activation_bindings
    WHERE detail_ref IS NOT NULL AND json_extract(detail_ref,'$.assembly_id')<>activation_snapshot_id
    AND json_extract(detail_ref,'$.assembly_id')<>'{RESOURCE_BODY_OWNER}'
    UNION
    SELECT activation_snapshot_id,json_extract(snapshot_ref,'$.assembly_id') FROM resource_activation_bindings
    WHERE snapshot_ref IS NOT NULL AND json_extract(snapshot_ref,'$.assembly_id')<>activation_snapshot_id
),
retained(snapshot_id) AS (
    SELECT snapshot_id FROM protected
    UNION
    SELECT dependency_id FROM dependencies JOIN retained USING(snapshot_id)
)
SELECT snapshot_id FROM retained
"""


def retire_settled_activation_payloads(connection: sqlite3.Connection) -> int:
    candidates = connection.execute(_CANDIDATES).fetchall()
    if not candidates:
        return 0

    if pending_skill_selections(connection.execute(
        "SELECT source_id,name,selection_sequence,latest_visible_selection_sequence "
        "FROM context_source_control_states JOIN database_meta USING(session_id,thread_id) "
        "WHERE singleton_id=1 AND source_kind='skill' AND selection_sequence>0",
    )):
        return 0

    retained = {row[0] for row in connection.execute(_RETAINED)}
    retired = [row for row in candidates if row[2] not in retained]
    if not retired:
        return 0

    owner_key = "WHERE session_id=? AND thread_id=? AND activation_snapshot_id=?"
    connection.executemany("DELETE FROM resource_activation_bindings " + owner_key, retired)
    connection.executemany("UPDATE resource_activation_snapshots SET payload_retired=1 " + owner_key, retired)
    return len(retired)


def unlink_retired_activation_payloads(connection: sqlite3.Connection) -> int:
    """限量清除旧请求绑定，返回影响行数供维护决定是否续跑。"""
    return connection.execute(
        "UPDATE context_assemblies AS assembly SET activation_snapshot_id=NULL "
        "WHERE assembly.rowid IN ("
        "SELECT request.rowid FROM context_assemblies request "
        "CROSS JOIN resource_activation_snapshots snapshot USING(session_id,thread_id,activation_snapshot_id) "
        "WHERE request.replay_retired_at IS NOT NULL AND request.activation_snapshot_id IS NOT NULL "
        "AND snapshot.payload_retired=1 ORDER BY request.rowid LIMIT 32)",
    ).rowcount
