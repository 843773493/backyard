"""v2 checkpoint pending-write/finalization storage owner。

写入通过 RolloutContextStore 的 v2 transaction 提交；这里不引入旧 message writer
或第二份 checkpoint 事实源。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from hashlib import sha256
from typing import TYPE_CHECKING

from langgraph.checkpoint.base import WRITES_IDX_MAP, PendingWrite

from app.core.sqlite_state import utc_now_text as _now
from app.services.infrastructure.rollout_context.checkpoint.codec.pending_messages import (
    MESSAGE_REFERENCE_SERIALIZER,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.message_writes import (
    PendingMessageReferences,
    original_write_fingerprint,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_state_values import (
    collect_unreferenced_checkpoint_state_values,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


def _pending_write_row(
    row: tuple[object, ...],
) -> tuple[str, str, int, str, str, bytes, int, str, str, str]:
    """严格解码 pending_writes，防止复制或读取时吞掉损坏行。"""
    if len(row) != 10:
        raise RuntimeError(f"pending_writes 行字段数非法: {len(row)}")
    (
        task_id,
        task_path,
        write_index,
        channel,
        serializer,
        value_blob,
        value_length,
        value_hash,
        status,
        created_at,
    ) = row
    task_id = strict_text(task_id, field="pending_writes.task_id")
    task_path = strict_text(task_path, field="pending_writes.task_path")
    channel = strict_text(channel, field="pending_writes.channel")
    if not isinstance(write_index, int) or isinstance(write_index, bool):
        raise TypeError("pending_writes.write_index 必须是整数")
    if write_index < 0 and WRITES_IDX_MAP.get(channel) != write_index:
        raise ValueError("pending_writes 负索引必须匹配 LangGraph 控制通道")
    serializer = strict_text(serializer, field="pending_writes.serializer_name")
    if not isinstance(value_blob, (bytes, bytearray)):
        raise TypeError("pending_writes.value_blob 必须是 bytes")
    value_blob = bytes(value_blob)
    value_length = strict_non_negative_int(
        value_length, field="pending_writes.value_length"
    )
    if value_length != len(value_blob):
        raise RuntimeError(
            "pending_writes.value_length 与 value_blob 长度不一致: "
            f"task={task_id}, path={task_path}, index={write_index}"
        )
    value_hash = strict_text(value_hash, field="pending_writes.value_hash")
    if value_hash != sha256(value_blob).hexdigest():
        raise RuntimeError(
            "pending_writes.value_hash 与 value_blob 不一致: "
            f"task={task_id}, path={task_path}, index={write_index}"
        )
    status = strict_text(status, field="pending_writes.status")
    if status != "pending":
        raise RuntimeError(f"pending_writes.status 非法: {status}")
    created_at = strict_text(created_at, field="pending_writes.created_at")
    return (
        task_id,
        task_path,
        write_index,
        channel,
        serializer,
        value_blob,
        value_length,
        value_hash,
        status,
        created_at,
    )


def _assert_one_row(cursor: sqlite3.Cursor, *, context: str) -> None:
    if cursor.rowcount != 1:
        raise RuntimeError(f"{context} 影响行数异常: {cursor.rowcount}")


_APPLIED_MESSAGE_WRITES = (
    "SELECT pending.rowid FROM pending_writes pending JOIN checkpoints checkpoint USING(checkpoint_id) "
    "WHERE pending.channel='messages' AND substr(pending.serializer_name,1,?)=? "
    "AND NOT EXISTS (SELECT 1 FROM executions active WHERE active.outcome='unknown') "
    "AND NOT EXISTS (SELECT 1 FROM execution_queue_pause) "
    "AND NOT EXISTS (SELECT 1 FROM context_epoch_transitions WHERE status='pending') "
    "AND EXISTS (SELECT 1 FROM checkpoints child INDEXED BY checkpoints_active_parent "
    "WHERE child.parent_checkpoint_id=checkpoint.checkpoint_id "
    "AND child.checkpoint_ns=checkpoint.checkpoint_ns AND child.status='active') "
    "AND NOT EXISTS (SELECT 1 FROM branches WHERE head_checkpoint_id=checkpoint.checkpoint_id) "
    "AND NOT EXISTS (SELECT 1 FROM retention_refs ref WHERE ref.status='active' "
    "AND (ref.reference_id=checkpoint.checkpoint_id OR ref.target_view_id=checkpoint.view_id)) "
)
_MESSAGE_REFERENCE_PREFIX = (len(MESSAGE_REFERENCE_SERIALIZER), MESSAGE_REFERENCE_SERIALIZER)


_SETTLED_CHECKPOINT_RUNTIME = """
WITH cutoffs AS MATERIALIZED (
    SELECT namespace.checkpoint_ns, (
        SELECT recent.commit_id FROM checkpoints recent
        WHERE recent.checkpoint_ns=namespace.checkpoint_ns AND recent.status='active'
        ORDER BY recent.commit_id DESC LIMIT 1 OFFSET 7
    ) AS cutoff
    FROM checkpoint_namespace_state namespace
)
SELECT checkpoint.checkpoint_id
FROM checkpoint_runtime runtime
CROSS JOIN checkpoints checkpoint ON checkpoint.checkpoint_id=runtime.checkpoint_id
JOIN cutoffs ON checkpoint.checkpoint_ns=cutoffs.checkpoint_ns
WHERE checkpoint.status='active'
AND NOT EXISTS (SELECT 1 FROM executions WHERE outcome='unknown')
AND NOT EXISTS (SELECT 1 FROM execution_queue_pause)
AND NOT EXISTS (SELECT 1 FROM context_epoch_transitions WHERE status='pending')
AND NOT EXISTS (SELECT 1 FROM fork_materializations WHERE status IN ('prepared','target_committed'))
AND (
    (checkpoint.checkpoint_kind='normal' AND checkpoint.commit_id<cutoffs.cutoff
        AND EXISTS (SELECT 1 FROM checkpoints child
            WHERE child.parent_checkpoint_id=checkpoint.checkpoint_id
            AND child.checkpoint_ns=checkpoint.checkpoint_ns AND child.status='active'))
    OR (checkpoint.checkpoint_kind='compaction' AND EXISTS (
        SELECT 1 FROM context_epoch_transitions transition
        JOIN context_assemblies assembly ON assembly.assembly_id=transition.consumed_assembly_id
        JOIN executions consumer ON consumer.execution_id=assembly.execution_id
        WHERE transition.checkpoint_ns=checkpoint.checkpoint_ns
        AND transition.source_checkpoint_id=checkpoint.checkpoint_id
        AND transition.target_view_id=checkpoint.view_id
        AND transition.reason='compaction' AND transition.status='consumed'
        AND assembly.status='terminal' AND consumer.outcome<>'unknown'
    ))
)
AND NOT EXISTS (SELECT 1 FROM branches WHERE head_checkpoint_id=checkpoint.checkpoint_id)
AND NOT EXISTS (SELECT 1 FROM retention_refs WHERE status='active'
    AND (reference_id=checkpoint.checkpoint_id OR target_view_id=checkpoint.view_id))
AND NOT EXISTS (SELECT 1 FROM fork_origins WHERE relationship='pinned'
    AND (source_checkpoint_id=checkpoint.checkpoint_id OR source_view_id=checkpoint.view_id))
ORDER BY checkpoint.commit_id
"""

_REDUNDANT_CHECKPOINTS = """
WITH latest_cut AS MATERIALIZED (
    SELECT branch_id,MAX(control_sequence) AS control_sequence FROM context_views
    WHERE view_kind='compaction' GROUP BY branch_id
), rewind_headers(sequence) AS MATERIALIZED (
    SELECT rewind_root_headers_control_sequence FROM context_block_page_entries
    UNION SELECT header.value FROM context_block_page_entries entry
        CROSS JOIN json_each(entry.rewind_root_headers_json) header
    UNION SELECT rewind_base_control_sequence FROM checkpoints
), delta_channels(name) AS MATERIALIZED (
    SELECT DISTINCT counter.key FROM checkpoints stored
    CROSS JOIN json_each(stored.metadata_json,'$.counters_since_delta_snapshot') counter
    WHERE counter.key<>'messages'
)
SELECT checkpoint.checkpoint_id
FROM latest_cut cut
JOIN checkpoints checkpoint ON checkpoint.branch_id=cut.branch_id
JOIN checkpoints parent ON parent.checkpoint_id=checkpoint.parent_checkpoint_id
    AND parent.checkpoint_ns=checkpoint.checkpoint_ns AND parent.branch_id=checkpoint.branch_id
    AND parent.commit_id=checkpoint.commit_id AND parent.status='active'
JOIN context_views view ON view.view_id=checkpoint.view_id
JOIN context_views previous ON previous.view_id=parent.view_id
    AND previous.block_set_sequence IS view.block_set_sequence
    AND previous.turn_set_sequence IS view.turn_set_sequence
JOIN checkpoint_context_source_uses sources ON sources.checkpoint_id=checkpoint.checkpoint_id
JOIN checkpoint_context_source_uses inherited ON inherited.checkpoint_id=parent.checkpoint_id
    AND inherited.source_version_id=sources.source_version_id
JOIN checkpoint_channels channel ON channel.checkpoint_id=checkpoint.checkpoint_id AND channel.channel_name='messages'
JOIN checkpoint_channels previous_channel ON previous_channel.checkpoint_id=parent.checkpoint_id
    AND previous_channel.channel_name='messages'
JOIN context_views messages ON messages.view_id=channel.context_view_id
JOIN context_views previous_messages ON previous_messages.view_id=previous_channel.context_view_id
    AND previous_messages.block_set_sequence IS messages.block_set_sequence
WHERE checkpoint.checkpoint_kind='normal' AND checkpoint.status='active'
AND checkpoint.control_sequence<cut.control_sequence
AND json_extract(checkpoint.metadata_json,'$.backyard_execution_binding') IS
    json_extract(parent.metadata_json,'$.backyard_execution_binding')
AND NOT EXISTS (SELECT 1 FROM executions WHERE outcome='unknown')
AND NOT EXISTS (SELECT 1 FROM execution_queue_pause)
AND NOT EXISTS (SELECT 1 FROM context_epoch_transitions WHERE status='pending')
AND NOT EXISTS (SELECT 1 FROM fork_materializations WHERE status IN ('prepared','target_committed'))
AND NOT EXISTS (
    SELECT 1 FROM checkpoint_channels stored JOIN delta_channels ON delta_channels.name=stored.channel_name
    WHERE stored.checkpoint_id=checkpoint.checkpoint_id
)
AND NOT EXISTS (SELECT 1 FROM checkpoint_runtime WHERE checkpoint_id=checkpoint.checkpoint_id)
AND NOT EXISTS (SELECT 1 FROM pending_writes WHERE checkpoint_id=checkpoint.checkpoint_id)
AND NOT EXISTS (SELECT 1 FROM rewind_headers WHERE sequence=checkpoint.control_sequence)
AND NOT EXISTS (SELECT 1 FROM branches WHERE head_checkpoint_id=checkpoint.checkpoint_id)
AND NOT EXISTS (SELECT 1 FROM context_epoch_transitions WHERE source_checkpoint_id=checkpoint.checkpoint_id)
AND NOT EXISTS (SELECT 1 FROM context_assemblies WHERE snapshot_view_id=checkpoint.view_id
    AND checkpoint.view_id<>parent.view_id)
AND NOT EXISTS (SELECT 1 FROM control_events WHERE checkpoint_id=checkpoint.checkpoint_id
    OR (view_id=checkpoint.view_id AND checkpoint.view_id<>parent.view_id)
    OR json_extract(payload_json,'$.state_header_checkpoint_id')=checkpoint.checkpoint_id)
AND NOT EXISTS (SELECT 1 FROM retention_refs WHERE status='active'
    AND (reference_id=checkpoint.checkpoint_id OR target_view_id=checkpoint.view_id))
AND NOT EXISTS (SELECT 1 FROM fork_origins WHERE relationship='pinned'
    AND (source_checkpoint_id=checkpoint.checkpoint_id OR source_view_id=checkpoint.view_id))
AND NOT EXISTS (SELECT 1 FROM fork_materializations
    WHERE source_checkpoint_id=checkpoint.checkpoint_id OR source_view_id=checkpoint.view_id)
ORDER BY checkpoint.control_sequence
"""


def _retire_redundant_checkpoints(connection: sqlite3.Connection, released_values: set[int]) -> int:
    """删除压缩前没有独立历史边界的运行图节点，保留冻结历史视图。"""
    retired = [row[0] for row in connection.execute(_REDUNDANT_CHECKPOINTS + "LIMIT 256")]
    if not retired:
        return 0
    selected = canonical_json_text(retired)
    released_values.update(value_id for (value_id,) in connection.execute(
        "SELECT binding.value_id FROM json_each(?) id "
        "CROSS JOIN checkpoints checkpoint ON checkpoint.checkpoint_id=id.value "
        "CROSS JOIN checkpoint_channel_bindings binding ON binding.checkpoint_sequence=checkpoint.control_sequence "
        "WHERE binding.value_id IS NOT NULL",
        (selected,),
    ))
    # 一次连接所有保留子节点，连续删除时直接接到最早保留的祖先。
    connection.execute(
        "WITH RECURSIVE removed AS MATERIALIZED ("
        "SELECT checkpoint.checkpoint_id,checkpoint.parent_checkpoint_id FROM json_each(?) id "
        "CROSS JOIN checkpoints checkpoint ON checkpoint.checkpoint_id=id.value"
        "), ancestry(checkpoint_id,retained_parent) AS ("
        "SELECT checkpoint_id,parent_checkpoint_id FROM removed "
        "WHERE parent_checkpoint_id NOT IN (SELECT checkpoint_id FROM removed) "
        "UNION ALL SELECT child.checkpoint_id,ancestry.retained_parent FROM ancestry "
        "JOIN removed child ON child.parent_checkpoint_id=ancestry.checkpoint_id"
        ") UPDATE checkpoints SET parent_checkpoint_id=ancestry.retained_parent FROM ancestry "
        "WHERE checkpoints.parent_checkpoint_id=ancestry.checkpoint_id "
        "AND checkpoints.checkpoint_id NOT IN (SELECT checkpoint_id FROM removed)",
        (selected,),
    )
    for table in ("checkpoint_context_source_uses", "checkpoints"):
        connection.execute(
            f"DELETE FROM {table} WHERE checkpoint_id IN (SELECT value FROM json_each(?))",
            (selected,),
        )
    return len(retired)


class RolloutWriteMixin:
    """pending write、checkpoint finalization 与删除 owner。"""

    def retire_settled_checkpoint_runtime(self, session_id: str, thread_id: str) -> int:
        """回收旧运行状态和已并入选集的消息写入，保留历史坐标。"""
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                if not (
                    connection.execute(_SETTLED_CHECKPOINT_RUNTIME + "LIMIT 1").fetchone()
                    or connection.execute(_APPLIED_MESSAGE_WRITES + "LIMIT 1", _MESSAGE_REFERENCE_PREFIX).fetchone()
                    or connection.execute(_REDUNDANT_CHECKPOINTS + "LIMIT 1").fetchone()
                ):
                    return 0
        except RolloutNotMaterializedError:
            return 0
        with self._storage.write_connection(session_id, thread_id) as connection:
            # 复核与回收在同一事务，新的 admission 不能夹在两者之间。
            connection.execute("BEGIN IMMEDIATE")
            released_values: set[int] = set()
            retired = [row[0] for row in connection.execute(_SETTLED_CHECKPOINT_RUNTIME + "LIMIT 256")]
            if retired:
                selected = canonical_json_text(retired)
                # 其它 Delta 通道仍沿父链找基准；保留它们的通道行及 pending 增量。
                delta = canonical_json_text([row[0] for row in connection.execute(
                    "SELECT DISTINCT counter.key FROM checkpoints checkpoint "
                    "JOIN json_each(checkpoint.metadata_json,'$.counters_since_delta_snapshot') counter "
                    "WHERE counter.key<>'messages'",
                )])
                connection.execute(
                    "DELETE FROM checkpoint_runtime WHERE checkpoint_id IN (SELECT value FROM json_each(?))",
                    (selected,),
                )
                connection.execute(
                    "DELETE FROM pending_writes WHERE checkpoint_id IN (SELECT value FROM json_each(?)) "
                    "AND channel NOT IN (SELECT value FROM json_each(?))",
                    (selected, delta),
                )
                released_values.update(value_id for (value_id,) in connection.execute(
                    "DELETE FROM checkpoint_channel_bindings WHERE channel_name<>'messages' "
                    "AND checkpoint_sequence IN (SELECT checkpoint.control_sequence FROM json_each(?) id "
                    "CROSS JOIN checkpoints checkpoint ON checkpoint.checkpoint_id=id.value) "
                    "AND channel_name NOT IN (SELECT value FROM json_each(?)) RETURNING value_id",
                    (selected, delta),
                ) if value_id is not None)
            applied = connection.execute(
                "DELETE FROM pending_writes WHERE rowid IN (" + _APPLIED_MESSAGE_WRITES + "LIMIT 256)",
                _MESSAGE_REFERENCE_PREFIX,
            ).rowcount
            redundant = _retire_redundant_checkpoints(connection, released_values)
            collect_unreferenced_checkpoint_state_values(connection, candidates=released_values)
            self._storage._commit_connection(connection)
            return len(retired) + applied + redundant

    def pending_writes(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        *,
        snapshot: RolloutReadSnapshot | None = None,
        requested_channels: frozenset[str] | None = None,
    ) -> list[PendingWrite]:
        strict_text(session_id, field="pending_writes.session_id")
        strict_text(thread_id, field="pending_writes.thread_id")
        strict_text(
            checkpoint_ns, field="pending_writes.checkpoint_ns", allow_empty=True
        )
        strict_text(checkpoint_id, field="pending_writes.checkpoint_id")

        def read(connection: sqlite3.Connection) -> list[PendingWrite]:
            self._storage._require_current_rollout_format(connection)
            channel_filter = ""
            parameters: tuple[object, ...] = (checkpoint_id,)
            if requested_channels is not None:
                if not requested_channels:
                    return []
                selected = sorted(requested_channels)
                channel_filter = f" AND channel IN ({','.join('?' for _ in selected)})"
                parameters += tuple(selected)
            rows = connection.execute(
                "SELECT task_id, task_path, write_index, channel, serializer_name, value_blob, value_length, value_hash, status, created_at FROM pending_writes WHERE checkpoint_id = ? AND status = 'pending'" + channel_filter + " ORDER BY task_path, task_id, write_index",
                parameters,
            ).fetchall()
            result: list[PendingWrite] = []
            references: PendingMessageReferences | None = None
            for raw_row in rows:
                (
                    task_id,
                    _task_path,
                    _write_index,
                    channel,
                    serializer,
                    blob,
                    _value_length,
                    _value_hash,
                    _status,
                    _created_at,
                ) = _pending_write_row(tuple(raw_row))
                if serializer.startswith(MESSAGE_REFERENCE_SERIALIZER):
                    # 同一读取事务只定位一次 JSONL；每条引用仍完整核对归属、版本与正文。
                    # 没有 canonical 引用的暂存/控制写入无需解析路径。
                    if references is None:
                        references = PendingMessageReferences(
                            self._storage, connection, session_id=session_id,
                            thread_id=thread_id, checkpoint_ns=checkpoint_ns,
                        )
                    value = references.restore(serializer, blob)
                else:
                    value = self._storage.decode_value((serializer, blob))
                result.append((task_id, channel, value))
            return result

        with self._storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot,
        ) as connection:
            return read(connection)


    def append_writes(
        self,
        *,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        writes: Iterable[tuple[str, object]],
        task_id: str,
        task_path: str,
    ) -> None:
        strict_text(session_id, field="append_writes.session_id")
        strict_text(thread_id, field="append_writes.thread_id")
        strict_text(
            checkpoint_ns,
            field="append_writes.checkpoint_ns",
            allow_empty=True,
        )
        strict_text(checkpoint_id, field="append_writes.checkpoint_id")
        strict_text(task_id, field="append_writes.task_id")
        strict_text(task_path, field="append_writes.task_path")
        with self._storage.write_connection(session_id, thread_id, checkpoint_ns) as connection:
            if connection.execute(
                "SELECT 1 FROM checkpoints checkpoint WHERE checkpoint_id=? "
                "AND NOT EXISTS (SELECT 1 FROM checkpoint_runtime runtime WHERE runtime.checkpoint_id=checkpoint.checkpoint_id) "
                "AND NOT EXISTS (SELECT 1 FROM branches WHERE status='active' "
                "AND head_checkpoint_id=checkpoint.checkpoint_id)",
                (checkpoint_id,),
            ).fetchone() is not None:
                raise ValueError(f"checkpoint-runtime-retired: {checkpoint_id}")
            for index, (channel, value) in enumerate(writes):
                serializer, blob, length, digest = self._storage._encode(value)
                channel = strict_text(channel, field="pending_writes.channel")
                # 官方控制槽可更新，且不能与恢复后节点的普通第零项互相占用。
                # 普通业务写入仍保持原有的不可变重试核对。
                index = WRITES_IDX_MAP.get(channel, index)
                expected = _pending_write_row(
                    (
                        task_id,
                        task_path,
                        index,
                        channel,
                        strict_text(
                            serializer, field="pending_writes.serializer_name"
                        ),
                        bytes(blob),
                        strict_non_negative_int(
                            length, field="pending_writes.value_length"
                        ),
                        strict_text(digest, field="pending_writes.value_hash"),
                        "pending",
                        _now(),
                    )
                )
                existing = connection.execute(
                    "SELECT task_id, task_path, write_index, channel, serializer_name, value_blob, value_length, value_hash, status, created_at FROM pending_writes WHERE checkpoint_id = ? AND task_id = ? AND task_path = ? AND write_index = ?",
                    (checkpoint_id, task_id, task_path, index),
                ).fetchone()
                if existing is not None:
                    stored = _pending_write_row(tuple(existing))
                    if index < 0:
                        if stored[:4] != expected[:4]:
                            raise RuntimeError("pending_writes 控制槽身份冲突")
                        cursor = connection.execute(
                            "UPDATE pending_writes SET serializer_name=?, value_blob=?, value_length=?, value_hash=? "
                            "WHERE checkpoint_id=? AND task_id=? AND task_path=? AND write_index=?",
                            (*expected[4:8], checkpoint_id, task_id, task_path, index),
                        )
                        _assert_one_row(cursor, context="更新 pending_writes 控制槽")
                        continue
                    if (stored[:4] != expected[:4] or stored[8] != expected[8]
                            or original_write_fingerprint(*stored[4:8], storage=self._storage) != original_write_fingerprint(*expected[4:8], storage=self._storage)):
                        raise RuntimeError(
                            "pending_writes 重试内容不一致: "
                            f"task={task_id}, path={task_path}, index={index}"
                        )
                    continue
                cursor = connection.execute(
                    "INSERT INTO pending_writes(checkpoint_id, task_id, task_path, write_index, channel, serializer_name, value_blob, value_length, value_hash, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        checkpoint_id,
                        *expected[:8],
                        expected[9],
                    ),
                )
                _assert_one_row(cursor, context="追加 pending_writes")
