"""Delta 恢复、Fork 与 Replay 使用的真实 checkpoint 父链。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from functools import lru_cache

from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
)

# 同一个不可变块在连续父链内复用首次计算的索引。owner 永远指向正文所在行。
REWIND_ROOT_HEADERS_JOIN_SQL = (
    "LEFT JOIN control_events header_event ON header_event.control_sequence=refs.rewind_root_headers_control_sequence "
    "LEFT JOIN checkpoint_channels header_channel ON header_channel.checkpoint_id=header_event.checkpoint_id "
    "AND header_channel.channel_name='messages' "
    "LEFT JOIN context_view_item_blocks header_refs INDEXED BY view_item_blocks_source "
    "ON header_refs.block_id=refs.block_id AND header_refs.view_id=header_channel.context_view_id "
    "LEFT JOIN json_each(COALESCE(refs.rewind_root_headers_json,header_refs.rewind_root_headers_json)) header "
    "ON header.key=member.item_id "
)


def write_checkpoint_rewind_index(connection: sqlite3.Connection, checkpoint_id: str) -> None:
    """在冻结事务内保存可达基点和每个可见根的连续成员边界。"""
    row = connection.execute(
        "SELECT current.view_id,current.branch_id,messages.context_view_id,view.control_sequence,"
        "parent.checkpoint_id,parent.status,parent.rewind_base_control_sequence,"
        "previous.context_view_id,previous_view.control_sequence "
        "FROM checkpoints current "
        "LEFT JOIN checkpoint_channels messages ON messages.checkpoint_id=current.checkpoint_id "
        "AND messages.channel_name='messages' "
        "LEFT JOIN context_views view ON view.view_id=messages.context_view_id "
        "LEFT JOIN checkpoints parent ON parent.checkpoint_id=current.parent_checkpoint_id "
        "AND parent.checkpoint_ns=current.checkpoint_ns "
        "LEFT JOIN checkpoint_channels previous ON previous.checkpoint_id=parent.checkpoint_id "
        "AND previous.channel_name='messages' "
        "LEFT JOIN context_views previous_view ON previous_view.view_id=previous.context_view_id "
        "WHERE current.checkpoint_id=?", (checkpoint_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Replay 索引缺少 checkpoint: {checkpoint_id}")
    history_view, branch, messages_view, sequence, parent_id, parent_status, parent_base, parent_view, parent_sequence = row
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
    # 块相同则沿实际父 checkpoint 复用根边界 owner。变动块只点查块内可见的 Turn 根。
    # 剪枝保留已提交的索引 owner，读取时按当前活动基点限界。
    connection.execute(
        "WITH boundaries AS MATERIALIZED ("
        "SELECT current_refs.block_ordinal, CASE WHEN same.view_id IS NULL THEN ("
        "SELECT NULLIF(json_group_object(current_member.item_id, json(COALESCE(("
        "SELECT json_quote(header.value) FROM context_membership_items member "
        "INDEXED BY membership_items_identity "
        "CROSS JOIN context_view_item_blocks refs INDEXED BY view_item_blocks_source "
        "ON refs.block_id=member.block_id AND refs.view_id=? "
        + REWIND_ROOT_HEADERS_JOIN_SQL
        + "WHERE member.item_id=current_member.item_id AND member.visible=1), json_quote(?)))), '{}') "
        "FROM context_membership_items current_member CROSS JOIN item_catalog item USING(item_id) "
        "WHERE current_member.block_id=current_refs.block_id AND current_member.visible=1 AND item.turn_scope='turn_root'"
        ") END AS headers, CASE WHEN same.rewind_root_headers_json IS NOT NULL THEN ? "
        "ELSE same.rewind_root_headers_control_sequence END AS owner "
        "FROM context_view_item_blocks current_refs "
        "LEFT JOIN context_view_item_blocks same INDEXED BY view_item_blocks_source "
        "ON same.block_id=current_refs.block_id AND same.view_id=? WHERE current_refs.view_id=?"
        ") UPDATE context_view_item_blocks SET rewind_root_headers_json=boundaries.headers, "
        "rewind_root_headers_control_sequence=boundaries.owner "
        "FROM boundaries WHERE view_id=? AND context_view_item_blocks.block_ordinal=boundaries.block_ordinal "
        "AND (rewind_root_headers_json IS NOT boundaries.headers OR rewind_root_headers_control_sequence IS NOT boundaries.owner)",
        (parent_view, parent_sequence if parent_id is not None else sequence,
         parent_sequence, parent_view, messages_view, messages_view),
    )


def rebuild_checkpoint_rewind_indexes(connection: sqlite3.Connection) -> None:
    """只在离线升级和已选定前缀的私有候选中按原提交顺序重算。"""
    for (checkpoint_id,) in connection.execute(
        "SELECT checkpoint.checkpoint_id FROM checkpoints checkpoint "
        "LEFT JOIN context_views view ON view.view_id=checkpoint.view_id ORDER BY view.control_sequence",
    ):
        write_checkpoint_rewind_index(connection, checkpoint_id)


def update_pruned_checkpoint_rewind_bases(
    connection: sqlite3.Connection, checkpoint_ns: str, checkpoint_ids: Sequence[str],
) -> None:
    """只更新本次新断点后的活动子树，不访问此前已隔断的分支。"""
    connection.execute(
        "WITH RECURSIVE affected(checkpoint_id,base) AS ("
        "SELECT child.checkpoint_id,view.control_sequence FROM json_each(?) pruned "
        "CROSS JOIN checkpoints child INDEXED BY checkpoints_active_parent "
        "ON child.parent_checkpoint_id=pruned.value "
        "CROSS JOIN context_views view ON view.view_id=child.view_id "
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
    """官方计数标识省略正文的Delta；已消费的EphemeralValue不依赖父链。"""
    return tuple(row[0] for row in connection.execute(
        "SELECT channel.channel_name FROM checkpoint_channels channel "
        "JOIN checkpoints checkpoint USING(checkpoint_id) WHERE checkpoint_id=? AND "
        "(channel.value_state='delta' OR (channel.value_state='absent' AND channel.channel_version IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM json_each(checkpoint.metadata_json,'$.counters_since_delta_snapshot') counter "
        "WHERE counter.key=channel.channel_name)))", (checkpoint_id,),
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
            if "messages" in remaining and "messages" not in rows:
                raise RuntimeError(f"checkpoint 缺少 messages channel: {cursor}")
            if cursor != checkpoint_id:
                yield cursor
                remaining = remaining.difference(
                    name for name, (state, _version) in rows.items()
                    if state in ({"view", "snapshot"} if name == "messages" else {"present"})
                )
            if parent is None and "messages" in remaining:
                state, version = rows["messages"]
                if version is not None and state == "delta":
                    raise RuntimeError(f"messages Delta 缺少基准且根 checkpoint 仍有消息版本: {cursor}")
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
    """读取与继承都必须证明 messages selection 属于精确冻结 checkpoint。"""
    owner = connection.execute(
        "SELECT messages.branch_id, messages.view_kind, messages.control_sequence, "
        "history.branch_id, history.control_sequence, event.checkpoint_id, "
        "event.view_id, event.branch_id, event.control_kind "
        "FROM context_views AS messages "
        "JOIN context_views AS history ON history.view_id = ? "
        "JOIN control_events AS event ON event.control_sequence = history.control_sequence "
        "WHERE messages.view_id = ?",
        (history_view_id, messages_view_id),
    ).fetchone()
    if (
        owner is None
        or owner[0] != branch_id
        or owner[1] != "checkpoint_messages"
        or owner[2] != owner[4]
        or owner[3] != branch_id
        or owner[5:] != (checkpoint_id, history_view_id, branch_id, "checkpoint_created")
    ):
        raise RuntimeError(f"checkpoint messages selection 与冻结 checkpoint 不一致: checkpoint_id={checkpoint_id}, messages_view_id={messages_view_id}, owner={owner!r}")
    strict_non_negative_int(owner[2], field="checkpoint messages context_views.control_sequence")
    return messages_view_id
