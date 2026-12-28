"""普通采用按原视图记录连续或等距的选段。来源、回执与无法证明等价的项保持显式。"""

from __future__ import annotations

import sqlite3
import weakref
from bisect import insort
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import orjson

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.prefix_epoch import SealedPrefixAssembly
from app.domain.itemized.selection import AdoptedSelection, LocalRefIndex
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    is_view_ancestor,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    BLOCK_SIZE,
)
from app.services.infrastructure.rollout_context.storage.guards import JsonlPrefix


class SelectionPage(NamedTuple):
    """完整页共享原目录，末页只保留不可变块位置，供下一笔事务验证连接。"""

    view_id: str
    rollout_id: str
    revision: int
    directory: int | None
    prefix_end: int
    page: int
    blocks: tuple[tuple[int, int], ...]


class FrameLayout(NamedTuple):
    """缓存选集单项帧的区间和例外位置，不持有正文和历次快照。"""

    # 提交绑定视图后临时快照会释放，活跃请求仍持有原封存前缀。
    prefix: weakref.ReferenceType[SealedPrefixAssembly]
    cursor: int
    entries: tuple[range | tuple[str, ...] | int, ...]

    def encode(self, snapshot: ContextAssemblySnapshot) -> dict[str, object]:
        frames = snapshot.seal_binding.prefix.state.frames
        return {"format_version": 1, "entries": [
            {"start": entry.start, "count": len(entry)} if isinstance(entry, range)
            else frames[entry].to_dict() if isinstance(entry, int) else entry
            for entry in self.entries
        ]}


# 计划起点、视图起点、选中总数、每段选中数、相邻段之间跳过的视图成员数。
_Range = tuple[int, int, int, int, int]

# 共享目录通过最大跨度限定反查窗口。一次远跳若被合并，会把所有成员的反查扩大到整份历史。
_MAX_RANGE_SPAN = BLOCK_SIZE


def _append_member(ranges: list[_Range], position: int, context: int) -> None:
    # 末段暂不合并，等下一次断开后才知道它的完整长度。每次追加只看最后两行。
    if ranges:
        start, first, count, _, _ = ranges[-1]
        if start + count == position and first + count == context:
            ranges[-1] = (start, first, count + 1, count + 1, 0)
            return
        if len(ranges) >= 2:
            ordinal, base, total, width, gap = ranges[-2]
            distance = first - (base + total + (total // width - 1) * gap)
            if (ordinal + total == start and width == count and distance > 0
                    and gap in (0, distance)):
                ranges[-2:] = [(ordinal, base, total + count, width, distance)]
    ranges.append((position, context, 1, 1, 0))


class RangeRoot(NamedTuple):
    directory: int
    prefix_end: int
    max_span: int
    selected_count: int


class SelectionLayout(NamedTuple):
    assembly_id: str
    index: LocalRefIndex
    page: SelectionPage
    ranges: tuple[_Range, ...]
    exceptions: tuple[int, ...]
    last_position: int
    frames: FrameLayout | None = None
    root: RangeRoot | None = None
    turn_id: str | None = None
    # 上次的用户根在跨轮后可以按普通成员合并。
    turn_root: int | None = None
    snapshot_blob: bytes | None = None
    view_revision: int | None = None
    index_identity: tuple[Path, int, int] | None = None
    jsonl_prefix: JsonlPrefix | None = None


def adopted_frames(
    snapshot: ContextAssemblySnapshot, inherited: SelectionLayout | None,
) -> FrameLayout | None:
    if snapshot.selection_policy == "derived_request":
        return None
    prefix = snapshot.seal_binding.prefix
    local = snapshot.selection.local_index if isinstance(snapshot.selection, AdoptedSelection) else None
    canonical = local.canonical if local is not None else ()
    prior = inherited.frames if inherited is not None else None
    start = cursor = 0
    entries: list[range | tuple[str, ...] | int] = []
    if (prior is not None and (previous := prior.prefix()) is not None
            and prefix.extends_frames(previous)):
        start = len(previous.state.frames)
        cursor = prior.cursor
        entries.extend(prior.entries)
    for pos, frame in enumerate(prefix.state.frames[start:], start):
        if frame.item_refs[0].ref_type != "canonical_item":
            entries.append(pos)
            continue
        # 同一载体可合并多个 Item，也可投影出多个消息。只有实际 ID 顺序相同的单项帧能并段。
        group = frame.item_ids()
        end = cursor + len(group)
        if end <= len(canonical) and group == tuple(ref.ref_id for ref in canonical[cursor:end]):
            if len(group) == 1:
                if entries and isinstance(entries[-1], range) and entries[-1].stop == cursor:
                    entries[-1] = range(entries[-1].start, end)
                else:
                    entries.append(range(cursor, end))
                cursor = end
                continue
            cursor = end
        entries.append(group)
    return FrameLayout(weakref.ref(prefix), cursor, tuple(entries))


def selection_page(connection: sqlite3.Connection, view_id: str) -> SelectionPage | None:
    rows = connection.execute(
        "SELECT meta.rollout_id,meta.selection_revision,sets.directory_id,sets.prefix_end,tail.page_ordinal,entry.block_ordinal,entry.block_id "
        "FROM context_views view CROSS JOIN context_block_sets sets ON sets.set_sequence=view.block_set_sequence "
        "CROSS JOIN context_block_page_refs tail ON tail.owner_set=sets.set_sequence "
        "CROSS JOIN context_block_page_entries entry USING(page_id) CROSS JOIN database_meta meta "
        "WHERE view.view_id=? AND meta.singleton_id=1 ORDER BY entry.block_ordinal", (view_id,),
    ).fetchall()
    if not rows:
        return None
    page = SelectionPage(view_id, *rows[0][:5], tuple(row[5:] for row in rows))
    if page.prefix_end > page.page or (page.prefix_end and page.directory is None):
        raise RuntimeError("context assembly selection manifest 冻结目录与末页冲突")
    return page


def _unchanged_prefix(
    connection: sqlite3.Connection, before: SelectionPage, after: SelectionPage,
) -> bool:
    if before.rollout_id != after.rollout_id or before.revision != after.revision or before.page > after.page:
        return False
    if before.prefix_end != before.page or after.prefix_end != after.page:
        # Fork 可裁出稀疏页。空隙里的目录项没有继承资格，按完整选集复核。
        return False
    if before.page and before.directory != after.directory:
        return False
    if before == after:
        return True
    if not is_view_ancestor(connection, before.view_id, after.view_id):
        return False
    blocks = after.blocks if before.page == after.page else tuple(connection.execute(
        "SELECT block_ordinal,block_id FROM context_block_page_refs page "
        "CROSS JOIN context_block_page_entries entry USING(page_id) "
        "WHERE page.directory_id=? AND page.page_ordinal=? ORDER BY block_ordinal",
        (after.directory, before.page),
    ))
    count = len(before.blocks)
    if len(blocks) < count or before.blocks[:-1] != blocks[:count - 1]:
        return False
    old_slot, old = before.blocks[-1]
    new_slot, new = blocks[count - 1]
    if old_slot != new_slot:
        return False
    if old == new:
        return True
    # 末块未满时可以以新块接续，旧成员的身份、位置和选择状态必须逐项相同。
    def members(block: int) -> list[tuple]:
        return connection.execute(
            "SELECT member_index,item_sequence,logical_item_ordinal,visible,source_value,context_selected,context_ordinal "
            "FROM context_membership_items WHERE block_id=? ORDER BY member_index", (block,),
        ).fetchall()
    prior = members(old)
    return bool(prior) and prior == members(new)[:len(prior)]


def inherited_layout(
    connection: sqlite3.Connection, local: LocalRefIndex | None, page: SelectionPage | None,
    predecessor: ContextAssemblySnapshot | None,
) -> SelectionLayout | None:
    cached = getattr(getattr(connection, "execution", None), "selection_layout", None)
    if (not isinstance(cached, SelectionLayout) or predecessor is None
            or predecessor.assembly_id != cached.assembly_id or not isinstance(predecessor.selection, AdoptedSelection)
            or cached.index is not predecessor.selection.local_index or page is None):
        return None
    if local is None or not local.extends(cached.index):
        return None
    prior_sources = tuple(position for position, _ in cached.index.sources)
    if tuple(position for position, _ in local.sources if position < len(cached.index.refs)) != prior_sources:
        return None
    if not _unchanged_prefix(connection, cached.page, page):
        return None
    return cached


def bind_ranges(
    connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
    page: SelectionPage | None, previous: SelectionLayout | None, protected: set[str],
) -> SelectionLayout | None:
    selection = snapshot.selection
    if page is None or not isinstance(selection, AdoptedSelection) or (index := selection.local_index) is None:
        return None
    # 上次末项可能作为派发标记的锚点显式保存。仅在进入本次内部时重新决定归属。
    start = previous.last_position if previous is not None else 0
    ranges = list(previous.ranges) if previous is not None else []
    exceptions = list(previous.exceptions[:-1]) if previous is not None else []
    root = previous.root if previous is not None else None
    turn_root = previous.turn_root if previous is not None else None
    tail = {ref.ref_id: position for position, ref in enumerate(index.refs[start:], start)
            if ref.ref_type == "canonical_item"}
    last = max(tail.values())
    if previous is not None and previous.turn_id != snapshot.turn_id and turn_root is not None:
        # 用户根可以在很长的工具轮之前。只点查这一项，不能从根开始重扫工具历史。
        if turn_root < start and (root is None or turn_root >= root.prefix_end):
            tail[index.refs[turn_root].ref_id] = turn_root
        turn_root = None
    # 从新成员反查本次真实页，不按物理序号或首尾推断连续性。
    members = {}
    for row in connection.execute(
        "SELECT item.item_id,member.context_ordinal,item.item_sequence,item.payload_length,item.source_revision,"
        "item.semantic_kind,item.payload_kind,item.status,"
        "CASE WHEN item.semantic_kind='user_input' THEN item.turn_scope='turn_root' AND item.turn_id<>? "
        "ELSE item.turn_scope='turn_member' AND item.semantic_kind NOT IN ('runtime_notice','task_input') END,"
        "EXISTS(SELECT 1 FROM item_resource_references resource WHERE resource.item_id=item.item_id "
        "AND resource.resource_kind='attachment'),"
        "item.semantic_kind='user_input' AND item.turn_scope='turn_root' AND item.turn_id=? "
        "FROM json_each(?) input CROSS JOIN item_catalog item ON item.item_id=input.value "
        "CROSS JOIN context_membership_items member INDEXED BY membership_items_identity USING(item_sequence) "
        "CROSS JOIN context_block_page_entries entry ON entry.block_id=member.block_id "
        "CROSS JOIN context_views view ON view.view_id=? "
        "WHERE member.visible=1 AND member.context_selected=1 AND member.source_kind='canonical' "
        f"AND {page_in_set_sql('entry', 'view.block_set_sequence')}",
        (snapshot.turn_id, snapshot.turn_id, orjson.dumps(tuple(tail)).decode(), snapshot.active_view_id),
    ):
        if row[0] in members:
            raise RuntimeError("context assembly selection manifest 视图重复包含同一成员")
        members[row[0]] = row[1:]
    for item_id, position in tail.items():
        member = members.get(item_id)
        ref = index.refs[position]
        if member is not None and member[-1]:
            turn_root = position
        # 历史用户根与普通成员共享冻结页。本轮根、引导和独立回执仍需按身份定点反查。
        if (member is None or member[0] is None or position == last or ref is index.canonical[0]
                or item_id in protected or member[-2] or not member[-3]
                or (ref.content_hash, ref.visibility, ref.protection, ref.base_delta_role) != (None, "internal", "public", "none")
                or member[1:7] != (ref.item_sequence, ref.content_length, ref.source_revision,
                                    ref.semantic_kind, ref.payload_kind, ref.status)):
            if position >= start:
                exceptions.append(position)
            continue
        if position < start:
            # 原根必是显式例外，私有段不会跨过它。按原位置补入，不移动冻结切点。
            exceptions.remove(position)
            insort(ranges, (position, member[0], 1, 1, 0))
        else:
            _append_member(ranges, position, member[0])
    return SelectionLayout(snapshot.assembly_id, index, page, tuple(ranges), tuple(exceptions), last,
                           root=root, turn_id=snapshot.turn_id, turn_root=turn_root)


_RANGE_COLUMNS = "plan_ordinal,context_start,member_count,run_length,gap_length"


def _span(row: _Range) -> int:
    _, _, count, width, gap = row
    return count + (count // width - 1) * gap


def _shared_ranges(rows: tuple[_Range, ...]) -> Iterator[_Range]:
    """只在发布稳定段时限制反查跨度。长等距选集在私有尾部仍可只用两行。"""
    for row in rows:
        if _span(row) <= _MAX_RANGE_SPAN:
            yield row
            continue
        position, start, count, width, gap = row
        # 宽段按连续部分切分，窄段合并能放进窗口的完整组。无需再读任何旧 Item。
        if width > _MAX_RANGE_SPAN:
            for base in range(0, count, width):
                for offset in range(0, width, _MAX_RANGE_SPAN):
                    length = min(width - offset, _MAX_RANGE_SPAN)
                    yield position + base + offset, start + base + base // width * gap + offset, length, length, 0
        else:
            step = (_MAX_RANGE_SPAN + gap) // (width + gap) * width
            for offset in range(0, count, step):
                length = min(count - offset, step)
                yield position + offset, start + offset + offset // width * gap, length, width, gap if length > width else 0


def publish_ranges(
    connection: sqlite3.Connection, layout: SelectionLayout, predecessor_id: str | None,
) -> SelectionLayout:
    """稳定段按主键只追加一次。尚可合并的末两段和短选集留在本次请求。"""
    seal, = connection.execute(
        "SELECT seal_sequence FROM context_assemblies WHERE assembly_id=?", (layout.assembly_id,),
    ).fetchone()
    root, ranges = layout.root, layout.ranges
    if len(ranges) > 8:
        ranges = (*_shared_ranges(ranges[:-2]), *ranges[-2:])
    if root is None and predecessor_id is not None and len(ranges) > 2:
        # 重启或重建后没有进程内证明。仅相同的有序段可以重新引用。
        row = connection.execute(
            "SELECT directory,prefix_end FROM context_range_roots "
            "JOIN context_assemblies USING(seal_sequence) WHERE assembly_id=?", (predecessor_id,),
        ).fetchone()
        if row is not None:
            prior = connection.execute(
                f"SELECT {_RANGE_COLUMNS} FROM context_range_segments WHERE directory=? "
                "AND plan_ordinal<? ORDER BY plan_ordinal", row[:2],
            )
            matched = count = span = 0
            for current, old in zip(ranges[:-2], prior):
                if current != old:
                    break
                matched += 1
                count += current[2]
                span = max(span, _span(current))
            if matched:
                end = ranges[matched - 1][0] + ranges[matched - 1][2]
                root = RangeRoot(row[0], end, span, count)
                ranges = ranges[matched:]
    if len(ranges) > 8:
        stable, ranges = ranges[:-2], ranges[-2:]
        directory, count = seal, 0
        if root is not None:
            directory, count = root.directory, root.selected_count
            # 分支在同一目录上已经追加过其他选段，不能改写旧请求。
            if connection.execute(
                "SELECT 1 FROM context_range_segments WHERE directory=? AND plan_ordinal>=? LIMIT 1",
                (directory, root.prefix_end),
            ).fetchone():
                connection.execute(
                    "INSERT INTO context_range_segments SELECT ?,plan_ordinal,context_start,member_count,"
                    "run_length,gap_length FROM context_range_segments WHERE directory=? AND plan_ordinal<?",
                    (seal, directory, root.prefix_end),
                )
                directory = seal
        connection.executemany(
            "INSERT INTO context_range_segments VALUES (?,?,?,?,?,?)",
            ((directory, *row) for row in stable),
        )
        written = tuple(connection.execute(
            f"SELECT {_RANGE_COLUMNS} FROM context_range_segments WHERE directory=? AND plan_ordinal>=? ORDER BY plan_ordinal",
            (directory, stable[0][0]),
        ))
        if written != stable:
            raise RuntimeError("context assembly selection manifest 新增选段不一致")
        span = max(root.max_span if root else 0, max(map(_span, stable)))
        root = RangeRoot(directory, stable[-1][0] + stable[-1][2], span, count + sum(r[2] for r in stable))
    if root is not None:
        connection.execute("INSERT INTO context_range_roots VALUES (?,?,?,?,?)", (seal, *root))
    connection.executemany(
        "INSERT INTO context_assembly_ranges VALUES (?,?,?,?,?,?)", ((seal, *row) for row in ranges),
    )
    return layout._replace(root=root, ranges=ranges)
