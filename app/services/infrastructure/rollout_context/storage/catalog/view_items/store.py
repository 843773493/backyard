"""共享不可变成员块；logical/context 坐标原样保存，业务选择由既有 owner 决定。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from itertools import batched, groupby
from typing import Literal

from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutViewPrefix,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

Member = tuple[str, int, int, str, int, int | None]
COLUMNS = "item_id,logical_item_ordinal,visible,source_kind,context_selected,context_ordinal"
BLOCK_SIZE = 16


def read_members(
    connection: sqlite3.Connection, view_id: str, *, prefix: RolloutViewPrefix | None = None,
) -> list[Member]:
    if prefix is not None:
        if prefix.view_id != view_id:
            raise ValueError("成员范围与 source view 不一致")
        return [tuple(row) for row in connection.execute(
            f"SELECT {COLUMNS} FROM context_view_item_blocks refs "
            "CROSS JOIN context_membership_items member ON member.block_id=refs.block_id "
            "WHERE refs.view_id=? AND refs.block_ordinal<=? AND member.logical_item_ordinal<=? "
            "ORDER BY refs.block_ordinal,member.member_index",
            (view_id, prefix.block_ordinal, prefix.last_included_ordinal),
        )]
    return [tuple(row) for row in connection.execute(
        f"SELECT {COLUMNS} FROM context_view_items WHERE view_id=? ORDER BY logical_item_ordinal,item_id",
        (view_id,),
    )]


def read_last_visible_ordinal(connection: sqlite3.Connection, view_id: str) -> int | None:
    """在块 owner 内读取可见边界，不物化整个逻辑成员集合。"""
    # 块按 logical_item_ordinal 有序发布；逆序走块与块内索引，
    # 只越过不可见尾部，不能按 canonical item 的物理写入顺序推导边界。
    row = connection.execute(
        "SELECT member.logical_item_ordinal FROM context_view_item_blocks AS refs "
        "CROSS JOIN context_membership_items AS member ON member.block_id=refs.block_id "
        "WHERE refs.view_id=? AND member.visible=1 "
        "ORDER BY refs.block_ordinal DESC,member.logical_item_ordinal DESC LIMIT 1",
        (view_id,),
    ).fetchone()
    return row[0] if row is not None else None


def validate_block_order(connection: sqlite3.Connection) -> None:
    """显式完整校验核对块顺序，普通追加与边界读取不遍历旧块。"""
    invalid = connection.execute(
        "SELECT view_id,block_ordinal FROM ("
        "SELECT refs.view_id,refs.block_ordinal,MIN(member.logical_item_ordinal) AS first_ordinal,"
        "LAG(MAX(member.logical_item_ordinal)) OVER (PARTITION BY refs.view_id "
        "ORDER BY refs.block_ordinal) AS previous_last "
        "FROM context_view_item_blocks AS refs LEFT JOIN context_membership_items AS member "
        "ON member.block_id=refs.block_id GROUP BY refs.view_id,refs.block_ordinal) "
        "WHERE first_ordinal IS NULL OR first_ordinal<=previous_last LIMIT 1",
    ).fetchone()
    if invalid is not None:
        raise RuntimeError(f"context view 成员块为空或逻辑坐标顺序冲突: {invalid[0]}/{invalid[1]}")


def require_member_block_hash(block_id: int, digest: str | None, rows: list[tuple]) -> None:
    if (not rows or any(row[0] != index for index, row in enumerate(rows))
            or sha256_jcs([list(row[1:]) for row in rows]) != digest):
        raise ValueError(f"source-mismatch: view member block hash 不一致: {block_id}")


def recovery_members_match(connection: sqlite3.Connection, view_id: str) -> bool:
    """只读新 head 的选集来源，核对成员坐标并判断展示与恢复能否共用成员块。"""
    cursor = connection.execute(
        f"SELECT refs.block_ordinal,refs.block_id,block.content_hash,member.member_index,{COLUMNS} "
        "FROM context_view_item_blocks refs LEFT JOIN context_membership_blocks block USING(block_id) "
        "LEFT JOIN context_membership_items member USING(block_id) WHERE refs.view_id=? "
        "ORDER BY refs.block_ordinal,member.member_index", (view_id,),
    )
    same = True
    for (_ordinal, block_id, digest), block in groupby(cursor, key=lambda row: row[:3]):
        rows = [row[3:] for row in block]
        require_member_block_hash(block_id, digest, rows)
        same = same and all(
            visible == selected == 1 and logical == context
            for _, _, logical, visible, _, selected, context in rows
        )
    return same


def store_block(
    connection: sqlite3.Connection, members: list[Member], *,
    database: Literal["main", "frozen"] = "main",
) -> int:
    """只存不可变有序块；view 级唯一性由发布入口整体检查。"""
    if not connection.in_transaction:
        raise RuntimeError("view members 写入必须位于原事务内")
    key = sha256_jcs([list(row) for row in members])
    existing = connection.execute(
        f"SELECT block_id FROM {database}.context_membership_blocks WHERE content_hash=?", (key,),
    ).fetchone()
    if existing is not None:
        stored = [tuple(row) for row in connection.execute(
            f"SELECT {COLUMNS} FROM {database}.context_membership_items WHERE block_id=? ORDER BY member_index",
            (existing[0],),
        )]
        if stored != members:
            raise ValueError(f"source-mismatch: view member block 同版本异内容: {key}")
        return existing[0]
    block = connection.execute(
        f"INSERT INTO {database}.context_membership_blocks(content_hash) VALUES (?)", (key,),
    ).lastrowid
    connection.executemany(
        f"INSERT INTO {database}.context_membership_items(block_id,member_index,{COLUMNS}) VALUES (?,?,?,?,?,?,?,?)",
        ((block, index, *row) for index, row in enumerate(members)),
    )
    return block


def replace_members(connection: sqlite3.Connection, view_id: str, members: Iterable[Member]) -> None:
    """在同一事务发布有序块引用；没有逐 view 的完整成员副本。"""
    if not connection.in_transaction:
        raise RuntimeError("view members 发布必须位于原事务内")
    if connection.execute("SELECT 1 FROM context_views WHERE view_id=?", (view_id,)).fetchone() is None:
        raise ValueError(f"source-mismatch: view 不存在: {view_id}")
    rows = sorted((tuple(row) for row in members), key=lambda row: (row[1], row[0]))
    for field in (0, 1, 5):
        values = [row[field] for row in rows if row[field] is not None]
        if len(values) != len(set(values)):
            raise sqlite3.IntegrityError(f"context_view_items 唯一坐标冲突: {view_id}/{field}")
    connection.execute("DELETE FROM context_view_item_blocks WHERE view_id=?", (view_id,))
    insert_ordered_members(connection, view_id, rows)


def insert_ordered_members(connection: sqlite3.Connection, view_id: str, members: Iterable[Member]) -> None:
    """写入空 view；调用方保证 item 和 context 坐标唯一，按 logical 坐标供给。"""
    if not connection.in_transaction:
        raise RuntimeError("view members 写入必须位于原事务内")
    previous: int | None = None
    for index, rows in enumerate(batched(members, BLOCK_SIZE)):
        for row in rows:
            if row[1] is None or (previous is not None and row[1] <= previous):
                raise sqlite3.IntegrityError(f"context_view_items 逻辑坐标冲突: {view_id}")
            previous = row[1]
        connection.execute(
            "INSERT INTO context_view_item_blocks(view_id,block_ordinal,block_id) VALUES (?,?,?)",
            (view_id, index, store_block(connection, list(rows))),
        )


def append_members(connection: sqlite3.Connection, view_id: str, members: Iterable[Member]) -> None:
    """追加 active view owner 已查重、分配好递增坐标的新成员。"""
    if not connection.in_transaction:
        raise RuntimeError("view members 追加必须位于原事务内")
    if connection.execute("SELECT 1 FROM context_views WHERE view_id=?", (view_id,)).fetchone() is None:
        raise ValueError(f"source-mismatch: view 不存在: {view_id}")
    rows = [tuple(row) for row in members]
    if not rows:
        return
    tail = connection.execute(
        "SELECT block_ordinal,block_id FROM context_view_item_blocks "
        "WHERE view_id=? ORDER BY block_ordinal DESC LIMIT 1", (view_id,),
    ).fetchone()
    start = 0
    if tail is not None:
        start = tail[0]
        previous = [tuple(row) for row in connection.execute(
            f"SELECT {COLUMNS} FROM context_membership_items WHERE block_id=? ORDER BY member_index",
            (tail[1],),
        )]
        # item 查重与坐标分配已由 _append_context_view_items 完成；完整旧块保持原引用，
        # 只合并末尾不足一块的成员，不能再读回全部历史、重算每个旧块摘要。
        if len(previous) == BLOCK_SIZE:
            start += 1
        else:
            rows = previous + rows
    blocks = [store_block(connection, rows[index:index + BLOCK_SIZE]) for index in range(0, len(rows), BLOCK_SIZE)]
    connection.execute("DELETE FROM context_view_item_blocks WHERE view_id=? AND block_ordinal>=?", (view_id, start))
    connection.executemany(
        "INSERT INTO context_view_item_blocks(view_id,block_ordinal,block_id) VALUES (?,?,?)",
        ((view_id, start + index, block) for index, block in enumerate(blocks)),
    )


def clone_members(
    connection: sqlite3.Connection, source_view: str, target_view: str, *, copy_rewind_headers: bool = False,
) -> None:
    if not connection.in_transaction:
        raise RuntimeError("view members 克隆必须位于原事务内")
    connection.execute(
        "INSERT INTO context_view_item_blocks(view_id,block_ordinal,block_id,rewind_root_headers_control_sequence) "
        "SELECT ?,refs.block_ordinal,refs.block_id,CASE WHEN ? THEN COALESCE("
        "refs.rewind_root_headers_control_sequence,CASE WHEN refs.rewind_root_headers_json IS NOT NULL THEN view.control_sequence END"
        ") END FROM context_views view CROSS JOIN context_view_item_blocks refs ON refs.view_id=view.view_id "
        "WHERE view.view_id=?",
        (target_view, copy_rewind_headers, source_view),
    )


def set_context_selection(connection: sqlite3.Connection, view_id: str, item_id: str, *, selected: bool) -> None:
    """只替换命中成员所在的不可变块，历史 view 的旧引用保持冻结。"""
    if not connection.in_transaction:
        raise RuntimeError("context selection 修改必须位于原事务内")
    found = connection.execute(
        "SELECT refs.block_ordinal,refs.block_id FROM context_view_item_blocks refs "
        "JOIN context_membership_items member ON member.block_id=refs.block_id "
        "WHERE refs.view_id=? AND member.item_id=?", (view_id, item_id),
    ).fetchall()
    if len(found) != 1:
        raise ValueError(f"context selection 缺少唯一历史成员: view_id={view_id}, item_id={item_id}")
    ordinal, block_id = found[0]
    members = [tuple(row) for row in connection.execute(
        f"SELECT {COLUMNS} FROM context_membership_items WHERE block_id=? ORDER BY member_index", (block_id,),
    )]
    current = next(row for row in members if row[0] == item_id)
    if bool(current[4]) == selected:
        return
    context_ordinal = connection.execute(
        "SELECT COALESCE(MAX(context_ordinal),-1)+1 FROM context_view_items WHERE view_id=?", (view_id,),
    ).fetchone()[0] if selected else None
    replacement = [(*row[:4], int(selected), context_ordinal) if row[0] == item_id else row for row in members]
    connection.execute(
        "UPDATE context_view_item_blocks SET block_id=? WHERE view_id=? AND block_ordinal=?",
        (store_block(connection, replacement), view_id, ordinal),
    )


def prune_members(connection: sqlite3.Connection) -> None:
    """fork 私有事务按已冻结 canonical 闭包裁剪各 view，不改共享块内容。"""
    views = connection.execute(
        "SELECT DISTINCT view_id FROM context_view_items WHERE item_id NOT IN (SELECT item_id FROM fork_selected_items)",
    ).fetchall()
    for (view_id,) in views:
        retained = connection.execute(
            f"SELECT {COLUMNS} FROM context_view_items WHERE view_id=? "
            "AND item_id IN (SELECT item_id FROM fork_selected_items) ORDER BY logical_item_ordinal,item_id",
            (view_id,),
        ).fetchall()
        replace_members(connection, view_id, retained)


def dispatched_reminder_anchors(
    connection: sqlite3.Connection, view_id: str, item_ids: Iterable[str],
) -> dict[str, tuple[str, int]]:
    """从指定提醒定点查首次实际派发及其前置根，登记事实本身不给予上下文资格。"""
    ids = tuple(item_ids)
    if not ids:
        return {}
    return {item_id: (root_id, ordinal) for item_id, root_id, ordinal in connection.execute(
        "SELECT item_id,root_id,plan_ordinal FROM ("
        "SELECT selected.ref_id AS item_id,turn.root_input_item_id AS root_id,selected.plan_ordinal,"
        "ROW_NUMBER() OVER (PARTITION BY selected.ref_id ORDER BY call.rowid) AS first_dispatch "
        "FROM json_each(?) notice CROSS JOIN context_assembly_selections selected "
        "ON selected.ref_type='canonical_item' AND selected.ref_id=notice.value AND selected.included=1 "
        "CROSS JOIN model_calls call ON call.assembly_id=selected.assembly_id "
        "CROSS JOIN executions execution ON execution.execution_id=call.execution_id "
        "CROSS JOIN turn_records turn ON turn.turn_id=execution.turn_id "
        "JOIN context_assembly_selections root ON root.assembly_id=selected.assembly_id "
        "AND root.ref_type='canonical_item' AND root.ref_id=turn.root_input_item_id AND root.included=1 "
        "AND root.plan_ordinal>selected.plan_ordinal "
        "WHERE call.dispatch_state IN ('dispatched','completed','failed') "
        "AND EXISTS (SELECT 1 FROM context_view_items member "
        "WHERE member.view_id=? AND member.item_id=turn.root_input_item_id AND member.visible=1)"
        ") WHERE first_dispatch=1",
        (canonical_json_text(ids), view_id),
    )}
