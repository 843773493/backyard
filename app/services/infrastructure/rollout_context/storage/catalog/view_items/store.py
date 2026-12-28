"""共享不可变成员块；logical/context 坐标原样保存，业务选择由既有 owner 决定。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from hashlib import sha256
from itertools import batched, groupby, zip_longest
from typing import Literal

from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    BLOCKS_PER_PAGE,
    EFFECTIVE_PREFIX_BLOCKS_SQL,
    page_in_set_sql,
    publish_block_pages,
    update_block_pages,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutViewPrefix,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

Member = tuple[str, int, int, str, int, int | None]
COLUMNS = "item_id,logical_item_ordinal,visible,source_kind,context_selected,context_ordinal"
BLOCK_SIZE = 16
_SOURCE_VALUES = {"canonical": b"\x01", "display_only": b"\x02"}

# 以冻结 view 和 context 上界定位所需成员块，逻辑坐标只用于展示。
EFFECTIVE_PREFIX_SQL = (
    "SELECT member.item_id,member.logical_item_ordinal,member.context_ordinal "
    f"FROM ({EFFECTIVE_PREFIX_BLOCKS_SQL.format(view_id='?', cutoff='?')}) refs "
    "CROSS JOIN context_membership_item_ids member USING(block_id) "
    "WHERE member.visible=1 AND member.context_selected=1 "
    "AND member.context_ordinal<=refs.upper_bound"
)


def effective_prefix_cutoff(
    connection: sqlite3.Connection, view_id: str, item_id: str, *, before: bool,
) -> int:
    row = find_selected_member(connection, view_id, item_id)
    if row is None or row[0] is None:
        raise ValueError("source-mismatch: 点击 item 不属于冻结 view 的有效上下文")
    return row[0] - int(before)


def read_members(
    connection: sqlite3.Connection, view_id: str, *, prefix: RolloutViewPrefix | None = None,
) -> list[Member]:
    if prefix is not None:
        if prefix.view_id != view_id:
            raise ValueError("成员范围与 source view 不一致")
        return [tuple(row) for row in connection.execute(
            f"SELECT {COLUMNS} FROM context_view_item_blocks refs "
            "CROSS JOIN context_membership_item_ids member ON member.block_id=refs.block_id "
            "WHERE refs.view_id=? AND refs.block_ordinal<=? AND member.logical_item_ordinal<=? "
            "ORDER BY refs.block_ordinal,member.member_index",
            (view_id, prefix.block_ordinal, prefix.last_included_ordinal),
        )]
    return [tuple(row) for row in json.loads(connection.execute(
        f"SELECT json_group_array(json_array({COLUMNS}) ORDER BY logical_item_ordinal,item_id) "
        "FROM context_view_items WHERE view_id=?", (view_id,),
    ).fetchone()[0])]


def find_selected_member(
    connection: sqlite3.Connection, view_id: str, item_id: str,
) -> tuple[int, str, str, str] | None:
    """从成员反查块和页，再按页与选集点查归属。"""
    return connection.execute(
        "SELECT member.context_ordinal,view.branch_id,view.view_kind,item.semantic_kind FROM context_views view "
        "CROSS JOIN item_catalog item ON item.item_id=? "
        "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
        "CROSS JOIN context_block_page_entries entry ON entry.block_id=member.block_id "
        "WHERE view.view_id=? AND member.visible=1 AND member.context_selected=1 "
        f"AND {page_in_set_sql('entry', 'view.block_set_sequence')} LIMIT 1",
        (item_id, view_id),
    ).fetchone()


def read_last_visible_ordinal(
    connection: sqlite3.Connection, view_id: str, *, context_cutoff: int | None = None,
    commit_cutoff: int | None = None,
) -> int | None:
    """在块 owner 内读取可见边界，不物化整个逻辑成员集合。"""
    if context_cutoff is not None:
        row = connection.execute(
            f"SELECT MAX(prefix.logical_item_ordinal) FROM ({EFFECTIVE_PREFIX_SQL}) prefix "
            "JOIN item_catalog item USING(item_id) WHERE (? IS NULL OR item.commit_id<=?)",
            (view_id, context_cutoff, commit_cutoff, commit_cutoff),
        ).fetchone()
        return row[0]
    # 优先点查末页；只在末页不可见时逆序寻找最近的可见前缀页。
    row, = connection.execute(
        """
        WITH selected_set AS MATERIALIZED (
            SELECT sets.set_sequence,sets.directory_id,sets.prefix_end
            FROM context_views view JOIN context_block_sets sets ON sets.set_sequence=view.block_set_sequence
            WHERE view.view_id=?
        )
        SELECT COALESCE(
            (SELECT MAX(member.logical_item_ordinal)
             FROM context_block_page_refs tail
             CROSS JOIN context_block_page_entries entry ON entry.page_id=tail.page_id
             CROSS JOIN context_membership_items member ON member.block_id=entry.block_id
             WHERE tail.owner_set=(SELECT set_sequence FROM selected_set) AND member.visible=1),
            (SELECT ordinal FROM (
                SELECT (SELECT MAX(member.logical_item_ordinal)
                        FROM context_block_page_entries entry
                        CROSS JOIN context_membership_items member USING(block_id)
                        WHERE entry.page_id=page.page_id AND member.visible=1) AS ordinal
                FROM context_block_page_refs page
                WHERE page.directory_id=(SELECT directory_id FROM selected_set)
                    AND page.page_ordinal<(SELECT prefix_end FROM selected_set)
                ORDER BY page.page_ordinal DESC
             ) WHERE ordinal IS NOT NULL LIMIT 1)
        )
        """, (view_id,),
    ).fetchone()
    return row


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


def require_member_block_hash(block_id: int, digest: bytes | None, rows: list[tuple]) -> None:
    if (not rows or any(row[0] != index for index, row in enumerate(rows))
            or sha256(canonical_json_bytes([list(row[1:]) for row in rows])).digest() != digest):
        raise ValueError(f"source-mismatch: view member block hash 不一致: {block_id}")


def recovery_members_match(connection: sqlite3.Connection, view_id: str) -> bool:
    """只读新 head 的选集来源，核对成员坐标并判断展示与恢复能否共用成员块。"""
    cursor = connection.execute(
        f"SELECT refs.block_ordinal,refs.block_id,block.content_hash,member.member_index,{COLUMNS} "
        "FROM context_view_item_blocks refs LEFT JOIN context_membership_blocks block USING(block_id) "
        "LEFT JOIN context_membership_item_ids member USING(block_id) WHERE refs.view_id=? "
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
    key = sha256(canonical_json_bytes([list(row) for row in members])).digest()
    existing = connection.execute(
        f"SELECT block_id FROM {database}.context_membership_blocks WHERE content_hash=?", (key,),
    ).fetchone()
    if existing is not None:
        stored = [tuple(row) for row in connection.execute(
            f"SELECT {COLUMNS} FROM {database}.context_membership_item_ids WHERE block_id=? ORDER BY member_index",
            (existing[0],),
        )]
        if stored != members:
            raise ValueError(f"source-mismatch: view member block 同版本异内容: {key.hex()}")
        return existing[0]
    block = connection.execute(
        f"INSERT INTO {database}.context_membership_blocks(content_hash) VALUES (?)", (key,),
    ).lastrowid
    connection.executemany(
        f"INSERT INTO {database}.context_membership_items(block_id,member_index,item_sequence,"
        "logical_item_ordinal,visible,source_value,context_selected,context_ordinal) "
        f"VALUES (?,?,(SELECT item_sequence FROM {database}.item_catalog WHERE item_id=?),?,?,?,?,?)",
        ((block, index, item_id, logical, visible, _SOURCE_VALUES.get(source, source), selected, ordinal)
         for index, (item_id, logical, visible, source, selected, ordinal) in enumerate(members)),
    )
    return block


def _assign_member_set(connection: sqlite3.Connection, view_id: str, sequence: int | None) -> None:
    if connection.execute(
        "UPDATE context_views SET block_set_sequence=? WHERE view_id=?", (sequence, view_id),
    ).rowcount != 1:
        raise ValueError(f"source-mismatch: view 不存在: {view_id}")


def _new_member_set(
    connection: sqlite3.Connection, view_id: str, directory_id: int | None = None, prefix_end: int = 0,
) -> int:
    sequence, = connection.execute(
        "INSERT INTO context_block_sets(directory_id,prefix_end) VALUES (?,?) RETURNING set_sequence",
        (directory_id, prefix_end),
    ).fetchone()
    _assign_member_set(connection, view_id, sequence)
    return sequence


def make_members_writable(connection: sqlite3.Connection, view_id: str) -> int:
    previous, shared = connection.execute(
        "SELECT view.block_set_sequence, EXISTS (SELECT 1 FROM context_views other "
        "WHERE other.block_set_sequence=view.block_set_sequence AND other.view_id<>view.view_id) "
        "FROM context_views view WHERE view.view_id=?", (view_id,),
    ).fetchone()
    if previous is None:
        return _new_member_set(connection, view_id)
    if not shared:
        return previous
    sequence, = connection.execute(
        "INSERT INTO context_block_sets(directory_id,prefix_end) "
        "SELECT directory_id,prefix_end FROM context_block_sets WHERE set_sequence=? RETURNING set_sequence",
        (previous,),
    ).fetchone()
    connection.execute(
        "INSERT INTO context_block_page_refs(owner_set,page_ordinal,page_id,first_context_ordinal,"
        "question_ordinal,summary_ordinal,previous_reply_ordinal) SELECT ?,page_ordinal,page_id,first_context_ordinal,"
        "question_ordinal,summary_ordinal,previous_reply_ordinal FROM context_block_page_refs WHERE owner_set=?",
        (sequence, previous),
    )
    _assign_member_set(connection, view_id, sequence)
    return sequence


def _matching_prefix_directory(
    connection: sqlite3.Connection, source_view_id: str, rows: list[Member], prefix_end: int,
) -> int | None:
    source = connection.execute(
        "SELECT sets.directory_id FROM context_views view JOIN context_block_sets sets "
        "ON sets.set_sequence=view.block_set_sequence WHERE view.view_id=? AND sets.prefix_end>=?",
        (source_view_id, prefix_end),
    ).fetchone()
    if source is None:
        return None
    directory_id, = source
    # 回退可以过滤成员或改变上下文顺序；只有完整、逐坐标相同且不带旧回退 header 的页才能继承。
    source_rows = connection.execute(
        f"SELECT page.page_ordinal,entry.block_ordinal,member.member_index,{COLUMNS},"
        "entry.rewind_root_headers_json,entry.rewind_root_headers_control_sequence "
        "FROM context_block_page_refs page "
        "CROSS JOIN context_block_page_entries entry USING(page_id) "
        "LEFT JOIN context_membership_item_ids member USING(block_id) "
        "WHERE page.directory_id=? AND page.page_ordinal<? "
        "ORDER BY page.page_ordinal,entry.block_ordinal,member.member_index",
        (directory_id, prefix_end),
    )
    items_per_page = BLOCKS_PER_PAGE * BLOCK_SIZE
    expected = (
        (index // items_per_page, index // BLOCK_SIZE, index % BLOCK_SIZE, *rows[index], None, None)
        for index in range(prefix_end * items_per_page)
    )
    if all(actual == target for actual, target in zip_longest(source_rows, expected)):
        return directory_id
    return None


def replace_members(
    connection: sqlite3.Connection, view_id: str, members: Iterable[Member], *, prefix_source: str | None = None,
) -> None:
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
    items_per_page = BLOCKS_PER_PAGE * BLOCK_SIZE
    prefix_end = (len(rows) - 1) // items_per_page
    if prefix_source is not None and prefix_end > 0:
        directory_id = _matching_prefix_directory(connection, prefix_source, rows, prefix_end)
        if directory_id is not None:
            insert_ordered_members(
                connection, view_id, rows[prefix_end * items_per_page:], shared_prefix=(directory_id, prefix_end),
            )
            return
    insert_ordered_members(connection, view_id, rows)


def insert_ordered_members(
    connection: sqlite3.Connection, view_id: str, members: Iterable[Member],
    *, shared_prefix: tuple[int, int] | None = None,
) -> None:
    """发布新的块集；调用方保证 item 和 context 坐标唯一，按 logical 坐标供给。"""
    if not connection.in_transaction:
        raise RuntimeError("view members 写入必须位于原事务内")
    previous: int | None = None
    blocks = []
    for rows in batched(members, BLOCK_SIZE):
        for row in rows:
            if row[1] is None or (previous is not None and row[1] <= previous):
                raise sqlite3.IntegrityError(f"context_view_items 逻辑坐标冲突: {view_id}")
            previous = row[1]
        blocks.append(store_block(connection, list(rows)))
    if not blocks:
        _assign_member_set(connection, view_id, None)
        return
    directory_id, prefix_end = shared_prefix or (None, 0)
    sequence = _new_member_set(connection, view_id, directory_id, prefix_end)
    publish_block_pages(
        connection, sequence,
        ((i, block, None, None) for i, block in enumerate(blocks, start=prefix_end * BLOCKS_PER_PAGE)),
    )


def append_members(
    connection: sqlite3.Connection, view_id: str, members: Iterable[Member], *, inherit_roots: bool = False,
) -> None:
    """追加 active view owner 已查重、分配好递增坐标的新成员。"""
    if not connection.in_transaction:
        raise RuntimeError("view members 追加必须位于原事务内")
    if connection.execute("SELECT 1 FROM context_views WHERE view_id=?", (view_id,)).fetchone() is None:
        raise ValueError(f"source-mismatch: view 不存在: {view_id}")
    rows = [tuple(row) for row in members]
    if not rows:
        return
    tail = connection.execute(
        "SELECT entry.block_ordinal,entry.block_id,entry.rewind_root_headers_json,"
        "entry.rewind_root_headers_control_sequence FROM context_views view "
        "CROSS JOIN context_block_page_refs tail ON tail.owner_set=view.block_set_sequence "
        "CROSS JOIN context_block_page_entries entry ON entry.page_id=tail.page_id "
        "WHERE view.view_id=? ORDER BY entry.block_ordinal DESC LIMIT 1", (view_id,),
    ).fetchone()
    start = 0
    headers = None
    if tail is not None:
        start = tail[0]
        previous = [tuple(row) for row in connection.execute(
            f"SELECT {COLUMNS} FROM context_membership_item_ids WHERE block_id=? ORDER BY member_index",
            (tail[1],),
        )]
        # item 查重与坐标分配已由 _append_context_view_items 完成；完整旧块保持原引用，
        # 只合并末尾不足一块的成员，不能再读回全部历史、重算每个旧块摘要。
        if len(previous) == BLOCK_SIZE:
            start += 1
        else:
            rows = previous + rows
            if inherit_roots:
                # 新项全部属于原 Turn。尾块重写后旧块号失效，须从原 owner 解出根边界。
                headers = tail[2]
                if tail[3] is not None:
                    source = connection.execute(
                        "SELECT entry.rewind_root_headers_json FROM checkpoint_channel_bindings channel "
                        "CROSS JOIN context_views source ON source.creation_sequence=channel.view_sequence "
                        "CROSS JOIN context_block_page_entries entry ON entry.block_id=? "
                        "WHERE channel.checkpoint_sequence=? AND channel.channel_name='messages' "
                        f"AND {page_in_set_sql('entry', 'source.block_set_sequence')}",
                        (tail[1], tail[3]),
                    ).fetchone()
                    if source is None or source[0] is None:
                        raise RuntimeError(f"checkpoint 继承的回退边界缺失: {view_id}/{tail[1]}")
                    headers = source[0]
    blocks = [store_block(connection, rows[index:index + BLOCK_SIZE]) for index in range(0, len(rows), BLOCK_SIZE)]
    sequence = make_members_writable(connection, view_id)
    update_block_pages(connection, sequence, (
        (start + i, block, headers if i == 0 else None, None) for i, block in enumerate(blocks)
    ))


def clone_members(connection: sqlite3.Connection, source_view: str, target_view: str) -> None:
    if not connection.in_transaction:
        raise RuntimeError("view members 克隆必须位于原事务内")
    source_sequence, source_kind, target_kind = connection.execute(
        "SELECT source.block_set_sequence,source.view_kind,target.view_kind FROM context_views source "
        "CROSS JOIN context_views target WHERE source.view_id=? AND target.view_id=?",
        (source_view, target_view),
    ).fetchone()
    if source_sequence is None or source_kind == target_kind or "checkpoint_messages" not in (source_kind, target_kind):
        _assign_member_set(connection, target_view, source_sequence)
        return
    sequence = _new_member_set(connection, target_view)
    rows = connection.execute(
        "SELECT block_ordinal,block_id,NULL,NULL FROM context_view_blocks WHERE set_sequence=? ORDER BY block_ordinal",
        (source_sequence,),
    )
    publish_block_pages(connection, sequence, rows)


def share_rewind_member_set(connection: sqlite3.Connection, view_id: str, parent_view_id: str | None) -> bool:
    """相同的有序成员块也具有相同的根回退边界，可以直接继承父选集。"""
    current, parent = connection.execute(
        "SELECT current.block_set_sequence,parent.block_set_sequence FROM context_views current "
        "LEFT JOIN context_views parent ON parent.view_id=? WHERE current.view_id=?",
        (parent_view_id, view_id),
    ).fetchone()
    if current is None or current == parent:
        return True
    if parent is not None and connection.execute(
        "SELECT NOT EXISTS ("
        "SELECT 1 FROM context_view_blocks current LEFT JOIN context_view_blocks parent "
        "ON parent.set_sequence=? AND parent.block_ordinal=current.block_ordinal "
        "WHERE current.set_sequence=? AND parent.block_id IS NOT current.block_id"
        ") AND (SELECT count(*) FROM context_view_blocks WHERE set_sequence=?)="
        "(SELECT count(*) FROM context_view_blocks WHERE set_sequence=?)",
        (parent, current, parent, current),
    ).fetchone()[0]:
        _assign_member_set(connection, view_id, parent)
        return True
    return False


def set_context_selection(connection: sqlite3.Connection, view_id: str, item_id: str, *, selected: bool) -> None:
    """只替换命中成员所在的不可变块，历史 view 的旧引用保持冻结。"""
    if not connection.in_transaction:
        raise RuntimeError("context selection 修改必须位于原事务内")
    found = connection.execute(
        "SELECT refs.block_ordinal,refs.block_id FROM context_view_item_blocks refs "
        "JOIN context_membership_item_ids member ON member.block_id=refs.block_id "
        "WHERE refs.view_id=? AND member.item_id=?", (view_id, item_id),
    ).fetchall()
    if len(found) != 1:
        raise ValueError(f"context selection 缺少唯一历史成员: view_id={view_id}, item_id={item_id}")
    ordinal, block_id = found[0]
    members = [tuple(row) for row in connection.execute(
        f"SELECT {COLUMNS} FROM context_membership_item_ids WHERE block_id=? ORDER BY member_index", (block_id,),
    )]
    current = next(row for row in members if row[0] == item_id)
    if bool(current[4]) == selected:
        return
    context_ordinal = connection.execute(
        "SELECT COALESCE(MAX(context_ordinal),-1)+1 FROM context_view_items WHERE view_id=?", (view_id,),
    ).fetchone()[0] if selected else None
    replacement = [(*row[:4], int(selected), context_ordinal) if row[0] == item_id else row for row in members]
    sequence = make_members_writable(connection, view_id)
    update_block_pages(connection, sequence, [(ordinal, store_block(connection, replacement), None, None)])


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
        "FROM json_each(?) notice CROSS JOIN context_assembly_explicit_selections selected "
        "ON selected.ref_type='canonical_item' AND selected.ref_id=notice.value AND selected.included=1 "
        "CROSS JOIN model_calls call ON call.assembly_id=selected.assembly_id "
        "CROSS JOIN executions execution ON execution.execution_id=call.execution_id "
        "CROSS JOIN turn_records turn ON turn.turn_id=execution.turn_id "
        "JOIN context_assembly_explicit_selections root ON root.assembly_id=selected.assembly_id "
        "AND root.ref_type='canonical_item' AND root.ref_id=turn.root_input_item_id AND root.included=1 "
        "AND root.plan_ordinal>selected.plan_ordinal "
        "WHERE call.dispatch_state IN ('dispatched','completed','failed') "
        "AND EXISTS (SELECT 1 FROM context_view_items member "
        "WHERE member.view_id=? AND member.item_id=turn.root_input_item_id AND member.visible=1)"
        ") WHERE first_dispatch=1",
        (canonical_json_text(ids), view_id),
    )}
