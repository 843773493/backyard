"""旧资源激活保留身份和摘要，释放无恢复消费者的冻结正文。"""

from __future__ import annotations

import sqlite3

from app.services.infrastructure.rollout_context.assembly.content_store import (
    read_snapshot_manifest,
    read_snapshot_tool_definition_frames,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.tool_definitions import (
    definition_source_values_from_frames,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

# 持有原 rollout 写锁才发布退役。父 activation 和同 Turn retry 所借的正文沿原引用追溯。
_CANDIDATES = """
SELECT snapshot.session_id,snapshot.thread_id,snapshot.activation_snapshot_id
FROM resource_activation_snapshots snapshot
JOIN executions execution USING(session_id,thread_id,execution_id)
WHERE snapshot.payload_retired=0 AND execution.outcome<>'unknown'
AND NOT EXISTS (SELECT 1 FROM executions WHERE outcome='unknown')
AND NOT EXISTS (SELECT 1 FROM execution_queue_pause)
AND NOT EXISTS (SELECT 1 FROM context_source_control_states
    WHERE source_kind='skill' AND selection_sequence>latest_visible_selection_sequence)
AND NOT EXISTS (SELECT 1 FROM context_epoch_transitions WHERE status='pending')
AND NOT EXISTS (SELECT 1 FROM fork_materializations WHERE status IN ('prepared','target_committed'))
AND NOT EXISTS (SELECT 1 FROM retention_refs WHERE status='active')
"""

_RETAINED = """
WITH RECURSIVE
protected(snapshot_id) AS (
    SELECT activation.activation_snapshot_id
    FROM resource_activation_assembly_bindings activation
    JOIN context_assemblies assembly USING(assembly_id)
    WHERE assembly.replay_retired_at IS NULL
    UNION
    SELECT activation.activation_snapshot_id
    FROM tool_calls tool
    JOIN messages message ON message.message_sequence=tool.assistant_message_sequence
    JOIN item_catalog item ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length
    JOIN model_calls call ON call.model_call_id=json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id')
    JOIN resource_activation_assembly_bindings activation ON activation.assembly_id=call.assembly_id
    WHERE tool.tool_name IN ('search_tools','skill_load') AND tool.result_message_sequence IS NOT NULL
    UNION
    SELECT activation_snapshot_id FROM resource_activation_snapshots
    WHERE turn_id IN (
        SELECT view.head_turn_id FROM branches branch
        JOIN context_views view ON view.view_id=branch.head_view_id
        WHERE branch.status='active'
    )
    UNION SELECT value FROM json_each(?)
),
dependencies(snapshot_id,dependency_id) AS (
    SELECT activation_snapshot_id,parent_execution_snapshot_id FROM resource_activation_snapshots
    WHERE payload_retired=0 AND parent_execution_snapshot_id IS NOT NULL
    UNION
    SELECT activation_snapshot_id,json_extract(detail_ref,'$.assembly_id') FROM resource_activation_bindings
    WHERE detail_ref IS NOT NULL AND json_extract(detail_ref,'$.assembly_id')<>activation_snapshot_id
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

    retained = {row[0] for row in connection.execute(_RETAINED, ("[]",))}
    candidates = [row for row in candidates if row[2] not in retained]
    if not candidates:
        return 0

    definitions = set()
    for (raw,) in connection.execute("SELECT snapshot_json FROM context_assemblies"):
        frames = read_snapshot_tool_definition_frames(read_snapshot_manifest(raw))
        for value, _revision in definition_source_values_from_frames(frames):
            definitions.add(value.discovered_from.activation_snapshot_id)
            if value.definition is not None:
                definitions.add(value.definition.provenance.activation_snapshot_id)
    retained = {row[0] for row in connection.execute(_RETAINED, (canonical_json_text(sorted(definitions)),))}
    retired = [tuple(row) for row in candidates if row[2] not in retained]
    if not retired:
        return 0

    owner_key = "WHERE session_id=? AND thread_id=? AND activation_snapshot_id=?"
    connection.executemany("DELETE FROM resource_activation_bindings " + owner_key, retired)
    connection.executemany("UPDATE resource_activation_snapshots SET payload_retired=1 " + owner_key, retired)
    return len(retired)
