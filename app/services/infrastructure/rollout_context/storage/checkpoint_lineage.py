"""Delta 恢复、Fork 与 Replay 使用的真实 checkpoint 父链。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from functools import lru_cache
from typing import Literal

from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    update_block_pages,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    make_members_writable,
    share_rewind_member_set,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
)

# 同一个不可变块在连续父链内复用首次计算的索引。owner 永远指向正文所在行。
_REWIND_ROOT_CHANNEL_JOIN_SQL = (
    "LEFT JOIN checkpoint_channels header_channel ON header_channel.checkpoint_id=header_checkpoint.checkpoint_id "
    "AND header_channel.channel_name='messages' "
    "LEFT JOIN context_view_item_blocks header_refs "
    "ON header_refs.block_id=refs.block_id AND header_refs.view_id=header_channel.context_view_id "
    "LEFT JOIN json_each(COALESCE(refs.rewind_root_headers_json,header_refs.rewind_root_headers_json)) header "
    "ON header.key=member.item_id "
)

REWIND_ROOT_HEADERS_JOIN_SQL = (
    "LEFT JOIN checkpoints header_checkpoint ON header_checkpoint.control_sequence=refs.rewind_root_headers_control_sequence "
    "LEFT JOIN checkpoint_channel_bindings header_channel "
    "ON header_channel.checkpoint_sequence=header_checkpoint.control_sequence AND header_channel.channel_name='messages' "
    "LEFT JOIN context_views header_view ON header_view.creation_sequence=header_channel.view_sequence "
    "LEFT JOIN context_view_item_blocks header_refs "
    "ON header_refs.block_id=refs.block_id AND header_refs.view_id=header_view.view_id "
    "LEFT JOIN json_each(COALESCE(refs.rewind_root_headers_json,header_refs.rewind_root_headers_json)) header "
    "ON header.key=member.item_id "
)

# v37→v38 的离线回填发生在运行检查点独立编号之前。
_V38_REWIND_ROOT_HEADERS_JOIN_SQL = (
    "LEFT JOIN control_events header_checkpoint ON header_checkpoint.control_sequence=refs.rewind_root_headers_control_sequence "
    + _REWIND_ROOT_CHANNEL_JOIN_SQL
)

CHECKPOINT_INDEX_COLUMNS = (
    "c.checkpoint_id,c.checkpoint_ns,c.commit_id,c.message_sequence,c.message_count,"
    "c.parent_checkpoint_id,c.view_id,c.branch_id,c.checkpoint_version,c.checkpoint_timestamp,"
    "COALESCE(runtime.checkpoint_json,c.checkpoint_json),COALESCE(runtime.metadata_json,c.metadata_json),"
    "COALESCE(runtime.versions_seen_type,'json'),COALESCE(runtime.versions_seen_blob,X'7B7D'),"
    "COALESCE(runtime.pending_sends_type,'json'),COALESCE(runtime.pending_sends_blob,X'5B5D')"
)

INSERT_CHECKPOINT_RUNTIME = (
    "INSERT INTO checkpoint_runtime(checkpoint_id,checkpoint_json,metadata_json,"
    "versions_seen_type,versions_seen_blob,versions_seen_length,versions_seen_hash,"
    "pending_sends_type,pending_sends_blob,submitted_message_ranges_json) VALUES (?,?,?,?,?,?,?,?,?,?)"
)

_RUNTIME_METADATA = frozenset({
    "backyard_graph_execution", "backyard_graph_recovery_shape", "backyard_graph_recovery_extensions",
    "backyard_job_id", "backyard_session_id", "ls_integration", "lc_agent_name", "ls_provider",
})


def checkpoint_history_metadata(metadata: Mapping[str, object]) -> str:
    """仅保留旧检查点的历史注解、上下文来源与 Delta 计数。"""
    return canonical_json_text({key: value for key, value in metadata.items() if key not in _RUNTIME_METADATA})


def encode_submitted_message_ranges(sequences: Sequence[int], *, prefix: str | None = None) -> str:
    """保留检查点提交顺序，仅用于同 ID 的重试，不参与选集恢复。"""
    ranges: list[list[int]] = json.loads(prefix) if prefix is not None else []
    for sequence in sequences:
        if ranges and sequence == ranges[-1][1] + 1:
            ranges[-1][1] = sequence
        else:
            ranges.append([sequence, sequence])
    return canonical_json_text(ranges)


def write_checkpoint_rewind_index(
    connection: sqlite3.Connection, checkpoint_id: str, *,
    members: Literal["context_membership_items", "context_membership_item_ids"] = "context_membership_item_ids",
    shared_members: bool = True,
    inherited_roots: bool = False,
) -> None:
    """在冻结事务内保存可达基点和每个可见根的连续成员边界。"""
    current_sequence = "current.control_sequence" if shared_members else "view.control_sequence"
    previous_sequence = "parent.control_sequence" if shared_members else "previous_view.control_sequence"
    # 定点应用在真实通道主键上；LEFT JOIN 派生视图会物化全部历史通道。
    messages_view = "messages_view.view_id" if shared_members else "messages.context_view_id"
    previous_messages_view = "previous_messages_view.view_id" if shared_members else "previous.context_view_id"
    channels = (
        "LEFT JOIN checkpoint_channel_bindings messages ON messages.checkpoint_sequence=current.control_sequence "
        "AND messages.channel_name='messages' "
        "LEFT JOIN context_views messages_view ON messages_view.creation_sequence=messages.view_sequence "
        "LEFT JOIN checkpoint_channel_bindings previous ON previous.checkpoint_sequence=parent.control_sequence "
        "AND previous.channel_name='messages' "
        "LEFT JOIN context_views previous_messages_view ON previous_messages_view.creation_sequence=previous.view_sequence "
    ) if shared_members else (
        "LEFT JOIN checkpoint_channels messages ON messages.checkpoint_id=current.checkpoint_id "
        "AND messages.channel_name='messages' "
        "LEFT JOIN checkpoint_channels previous ON previous.checkpoint_id=parent.checkpoint_id "
        "AND previous.channel_name='messages' "
    )
    row = connection.execute(
        f"SELECT current.view_id,current.branch_id,{messages_view},{current_sequence},"
        "parent.checkpoint_id,parent.status,parent.rewind_base_control_sequence,"
        f"{previous_messages_view},{previous_sequence} "
        "FROM checkpoints current "
        "LEFT JOIN context_views view ON view.view_id=current.view_id "
        "LEFT JOIN checkpoints parent ON parent.checkpoint_id=current.parent_checkpoint_id "
        "AND parent.checkpoint_ns=current.checkpoint_ns "
        "LEFT JOIN context_views previous_view ON previous_view.view_id=parent.view_id "
        + channels + "WHERE current.checkpoint_id=?", (checkpoint_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Replay 索引缺少 checkpoint: {checkpoint_id}")
    history_view, branch, messages_view, sequence, parent_id, parent_status, parent_base, parent_view, parent_sequence = row
    if shared_members:
        require_checkpoint_messages_view(
            connection, checkpoint_id=checkpoint_id, history_view_id=history_view,
            branch_id=branch, messages_view_id=messages_view,
        )
    if parent_id is not None and (parent_base is None or parent_sequence is None or parent_sequence >= sequence):
        raise RuntimeError(f"Replay 索引的父 checkpoint 缺少有效提交顺序: {checkpoint_id}/{parent_id}")
    connection.execute(
        "UPDATE checkpoints SET rewind_base_control_sequence=? WHERE checkpoint_id=?",
        (parent_base if parent_status == "active" else sequence, checkpoint_id),
    )
    if inherited_roots:
        # 同一 Turn 的纯追加已连同不变的根边界复制成员页，父链基点仍须逐次推进。
        return
    if shared_members:
        if share_rewind_member_set(connection, messages_view, parent_view):
            return
        set_sequence = make_members_writable(connection, messages_view)
    # 块相同则沿实际父 checkpoint 复用根边界 owner。变动块只点查块内可见的 Turn 根。
    # 剪枝保留已提交的索引 owner，读取时按当前活动基点限界。
    boundaries_sql = (
        "WITH boundaries AS MATERIALIZED ("
        "SELECT current_refs.block_ordinal,current_refs.block_id, CASE WHEN same.view_id IS NULL THEN ("
        "SELECT NULLIF(json_group_object(current_member.item_id, json(COALESCE(("
        f"SELECT json_quote(header.value) FROM {members} member "
        "CROSS JOIN context_view_item_blocks refs "
        "ON refs.block_id=member.block_id AND refs.view_id=? "
        + (REWIND_ROOT_HEADERS_JOIN_SQL if shared_members else _V38_REWIND_ROOT_HEADERS_JOIN_SQL)
        + "WHERE member.item_id=current_member.item_id AND member.visible=1), json_quote(?)))), '{}') "
        f"FROM {members} current_member CROSS JOIN item_catalog item USING(item_id) "
        "WHERE current_member.block_id=current_refs.block_id AND current_member.visible=1 AND item.turn_scope='turn_root'"
        ") END AS headers, CASE WHEN same.rewind_root_headers_json IS NOT NULL THEN ? "
        "ELSE same.rewind_root_headers_control_sequence END AS owner "
        "FROM context_view_item_blocks current_refs "
        "LEFT JOIN context_view_item_blocks same "
        "ON same.block_id=current_refs.block_id AND same.view_id=? WHERE current_refs.view_id=?"
        ") "
    )
    binding = (parent_view, parent_sequence if parent_id is not None else sequence,
               parent_sequence, parent_view, messages_view, messages_view)
    predicate = ("view_id=? AND context_view_item_blocks.block_ordinal=boundaries.block_ordinal "
                 "AND (rewind_root_headers_json IS NOT boundaries.headers "
                 "OR rewind_root_headers_control_sequence IS NOT boundaries.owner)")
    if shared_members:
        changed = connection.execute(
            boundaries_sql + "SELECT boundaries.* FROM context_view_item_blocks CROSS JOIN boundaries WHERE "
            + predicate + " ORDER BY boundaries.block_ordinal", binding,
        ).fetchall()
        update_block_pages(connection, set_sequence, changed)
    else:
        # 仅供已登记 v37→v38 迁移，彼时仍用逐 view 块行。
        connection.execute(
            boundaries_sql + "UPDATE context_view_item_blocks SET rewind_root_headers_json=boundaries.headers,"
            "rewind_root_headers_control_sequence=boundaries.owner FROM boundaries WHERE " + predicate, binding,
        )


def rebuild_checkpoint_rewind_indexes(
    connection: sqlite3.Connection, *,
    members: Literal["context_membership_items", "context_membership_item_ids"] = "context_membership_item_ids",
    shared_members: bool = True,
) -> None:
    """只在离线升级和已选定前缀的私有候选中按原提交顺序重算。"""
    checkpoint_order = (
        "SELECT checkpoint_id FROM checkpoints ORDER BY control_sequence" if shared_members else
        "SELECT checkpoint.checkpoint_id FROM checkpoints checkpoint "
        "LEFT JOIN context_views view ON view.view_id=checkpoint.view_id ORDER BY view.control_sequence"
    )
    for (checkpoint_id,) in connection.execute(checkpoint_order):
        write_checkpoint_rewind_index(connection, checkpoint_id, members=members, shared_members=shared_members)


def update_pruned_checkpoint_rewind_bases(
    connection: sqlite3.Connection, checkpoint_ns: str, checkpoint_ids: Sequence[str],
) -> None:
    """只更新本次新断点后的活动子树，不访问此前已隔断的分支。"""
    connection.execute(
        "WITH RECURSIVE affected(checkpoint_id,base) AS ("
        "SELECT child.checkpoint_id,child.control_sequence FROM json_each(?) pruned "
        "CROSS JOIN checkpoints child INDEXED BY checkpoints_active_parent "
        "ON child.parent_checkpoint_id=pruned.value "
        "WHERE child.checkpoint_ns=? AND child.status='active' UNION ALL "
        "SELECT child.checkpoint_id,affected.base FROM affected "
        "CROSS JOIN checkpoints child INDEXED BY checkpoints_active_parent "
        "ON child.parent_checkpoint_id=affected.checkpoint_id "
        "WHERE child.checkpoint_ns=? AND child.status='active'"
        ") UPDATE checkpoints SET rewind_base_control_sequence=affected.base "
        "FROM affected WHERE checkpoints.checkpoint_id=affected.checkpoint_id",
        (canonical_json_text(checkpoint_ids), checkpoint_ns, checkpoint_ns),
    )


def delta_recovery_channels(connection: sqlite3.Connection, checkpoint_id: str) -> tuple[str, ...]:
    """仅非 messages Delta 需要沿父链找基准和已应用写入。"""
    return tuple(row[0] for row in connection.execute(
        "SELECT channel.channel_name FROM checkpoint_channels channel "
        "JOIN checkpoints checkpoint USING(checkpoint_id) WHERE checkpoint_id=? AND "
        "channel.channel_name<>'messages' AND channel.value_state='absent' AND channel.channel_version IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM json_each(checkpoint.metadata_json,'$.counters_since_delta_snapshot') counter "
        "WHERE counter.key=channel.channel_name)", (checkpoint_id,),
    ))


class DeltaHistoryReader:
    """同一读事务内复用原 checkpoint header 与 channel 事实。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self._step = lru_cache(maxsize=1024)(self._read_step)

    def _read_step(self, checkpoint_ns: str, cursor: str):
        checkpoint = self.connection.execute(
            "SELECT parent_checkpoint_id FROM checkpoints "
            "WHERE checkpoint_id=? AND checkpoint_ns=? AND status='active'",
            (cursor, checkpoint_ns),
        ).fetchone()
        if checkpoint is None:
            raise RuntimeError(f"checkpoint parent lineage 缺少已引用的祖先: {cursor}")
        rows = {row[0]: row[1:] for row in self.connection.execute(
            "SELECT channel_name,value_state,channel_version FROM checkpoint_channels WHERE checkpoint_id=?",
            (cursor,),
        )}
        return checkpoint[0], rows

    def path(
        self, checkpoint_id: str, *, checkpoint_ns: str, channels: Sequence[str],
    ) -> tuple[str, ...]:
        """返回目标之前、直到各通道基准的祖先；目标 pending 不在其中。"""
        return tuple(self._ancestors(checkpoint_id, checkpoint_ns, channels))

    def validate_retained_checkpoints(self) -> None:
        """在同一回收事务中复用已核验的祖先及其所需通道。"""
        verified: set[tuple[str, str, frozenset[str]]] = set()
        for checkpoint_id, namespace in self.connection.execute(
            "SELECT checkpoint_id,checkpoint_ns FROM checkpoints",
        ):
            channels = delta_recovery_channels(self.connection, checkpoint_id)
            for _ in self._ancestors(checkpoint_id, namespace, channels, verified):
                pass

    def _ancestors(
        self, checkpoint_id: str, checkpoint_ns: str, channels: Sequence[str],
        verified: set[tuple[str, str, frozenset[str]]] | None = None,
    ) -> Iterator[str]:
        remaining = frozenset(channels)
        visited: set[str] = set()
        checked: list[tuple[str, str, frozenset[str]]] = []
        cursor: str | None = checkpoint_id
        while cursor is not None and remaining:
            if cursor in visited:
                raise RuntimeError(f"checkpoint parent lineage 存在循环: {cursor}")
            visited.add(cursor)
            if verified is not None and cursor != checkpoint_id:
                proof = (checkpoint_ns, cursor, remaining)
                if proof in verified:
                    break
                checked.append(proof)
            parent, rows = self._step(checkpoint_ns, cursor)
            if cursor != checkpoint_id:
                yield cursor
                remaining = remaining.difference(
                    name for name, (state, _version) in rows.items() if state == "present"
                )
            cursor = parent
        if verified is not None:
            verified.update(checked)


def delta_history_path(
    connection: sqlite3.Connection, checkpoint_id: str, *,
    checkpoint_ns: str, channels: Sequence[str],
) -> tuple[str, ...]:
    return DeltaHistoryReader(connection).path(checkpoint_id, checkpoint_ns=checkpoint_ns, channels=channels)


def require_checkpoint_messages_view(
    connection: sqlite3.Connection, *, checkpoint_id: str,
    history_view_id: str, branch_id: str, messages_view_id: str,
) -> str:
    """沿冻结通道指针读取本分支在该检查点之前已发布的 messages 选集。"""
    owner = connection.execute(
        "SELECT messages.branch_id,messages.view_kind,messages.control_sequence,"
        "history.branch_id,checkpoint.control_sequence "
        "FROM checkpoints checkpoint JOIN context_views history ON history.view_id=checkpoint.view_id "
        "JOIN checkpoint_channels channel USING(checkpoint_id) "
        "JOIN context_views messages ON messages.view_id=channel.context_view_id "
        "WHERE history.view_id=? AND checkpoint.checkpoint_id=? AND messages.view_id=? "
        "AND checkpoint.branch_id=history.branch_id AND channel.channel_name='messages' "
        "AND channel.storage_kind='rollout_view' AND channel.value_state IN ('view','delta','snapshot') "
        "AND channel.value_id IS NULL AND channel.value_session_id IS NULL AND channel.value_thread_id IS NULL",
        (history_view_id, checkpoint_id, messages_view_id),
    ).fetchone()
    if (
        owner is None
        or owner[0] != branch_id
        or owner[1] != "checkpoint_messages"
        or owner[3] != branch_id
        or owner[2] is None
        or owner[4] is None
        or owner[2] > owner[4]
    ):
        raise RuntimeError(f"checkpoint messages selection 与冻结 checkpoint 不一致: checkpoint_id={checkpoint_id}, messages_view_id={messages_view_id}, owner={owner!r}")
    strict_non_negative_int(owner[2], field="checkpoint messages context_views.control_sequence")
    return messages_view_id
