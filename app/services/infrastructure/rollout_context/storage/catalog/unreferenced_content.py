"""仅回收无引用不可变内容；所有历史checkpoint/view/assembly仍是保留根。"""

from __future__ import annotations

import sqlite3

from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    COLUMNS,
    require_member_block_hash,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    DeltaHistoryReader,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_state_values import (
    read_state_value,
)


def collect_unreferenced_content(connection: sqlite3.Connection) -> dict[str, int]:
    """先核完整依赖闭包，再在调用方原事务内删除；不改历史期限或增量基准。"""
    if not connection.in_transaction:
        raise RuntimeError("不可变内容回收必须位于原事务内")
    if connection.execute(
        "SELECT 1 FROM checkpoint_channel_bindings channel LEFT JOIN checkpoints checkpoint "
        "ON checkpoint.control_sequence=channel.checkpoint_sequence "
        "WHERE checkpoint.checkpoint_id IS NULL LIMIT 1",
    ).fetchone() is not None:
        raise ValueError("source-mismatch: 回收前发现checkpoint channel悬空引用")
    for value_id, session, thread, namespace, channel, version in connection.execute(
        "SELECT channel.value_id,channel.value_session_id,channel.value_thread_id,checkpoint.checkpoint_ns,"
        "channel.channel_name,channel.channel_version FROM checkpoint_channels channel "
        "JOIN checkpoints checkpoint USING(checkpoint_id) WHERE channel.value_id IS NOT NULL",
    ):
        read_state_value(connection, value_id, channel=channel, version=version,
                         checkpoint_ns=namespace, session_id=session, thread_id=thread)
    DeltaHistoryReader(connection).validate_retained_checkpoints()
    if connection.execute(
        "SELECT 1 FROM context_view_blocks refs "
        "LEFT JOIN context_block_sets sets USING(set_sequence) "
        "LEFT JOIN context_membership_blocks block ON block.block_id=refs.block_id "
        "WHERE sets.set_sequence IS NULL OR block.block_id IS NULL LIMIT 1",
    ).fetchone() is not None:
        raise ValueError("source-mismatch: 回收前发现view成员块悬空引用")
    for block, digest in connection.execute(
        "SELECT block_id,content_hash FROM context_membership_blocks "
        "WHERE block_id IN (SELECT block_id FROM context_view_blocks)",
    ):
        rows = connection.execute(
            f"SELECT member_index,{COLUMNS} FROM context_membership_item_ids WHERE block_id=? ORDER BY member_index",
            (block,),
        ).fetchall()
        require_member_block_hash(block, digest, rows)
    # 到此所有保留根均已通过核验；以下删除由原事务一起提交或回滚。
    states = connection.execute(
        "DELETE FROM checkpoint_state_values WHERE value_id NOT IN "
        "(SELECT value_id FROM checkpoint_channels WHERE value_id IS NOT NULL)",
    ).rowcount
    collect_unreferenced_assembly_descriptions(connection)
    members = connection.execute(
        "DELETE FROM context_membership_items WHERE block_id NOT IN (SELECT block_id FROM context_view_blocks)",
    ).rowcount
    blocks = connection.execute(
        "DELETE FROM context_membership_blocks WHERE block_id NOT IN (SELECT block_id FROM context_view_blocks)",
    ).rowcount
    return {"state_values": states, "membership_items": members, "membership_blocks": blocks}


def collect_unreferenced_assembly_descriptions(connection: sqlite3.Connection) -> None:
    """只清理本次请求退役可释放的内容，不读取 checkpoint 或 canonical 正文。"""
    if not connection.in_transaction:
        raise RuntimeError("assembly 内容回收必须位于原事务内")
    for role in ("selection", "contribution"):
        connection.execute(
            f"DELETE FROM context_assembly_{role}_descriptions AS description "
            f"WHERE NOT EXISTS (SELECT 1 FROM context_assembly_{role}_uses used "
            "WHERE used.description_id=description.description_id)",
        )
    connection.execute(
        "DELETE FROM context_assembly_contribution_keys AS key WHERE NOT EXISTS ("
        "SELECT 1 FROM context_assembly_selection_uses used WHERE used.contribution_key=key.contribution_key)",
    )
