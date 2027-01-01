"""同级顺序只由 catalog 事务维护。自动分支不分配位置。"""

import sqlite3
from dataclasses import dataclass, field

CHILD_ORDER = "coalesce(sibling_position, 0), kind != 'folder', catalog_casefold(display_name), node_id"
_STEP = 65536


def manual_order(connection: sqlite3.Connection, parent: str | None) -> bool:
    row = (connection.execute("SELECT manual_children FROM catalog_metadata WHERE singleton_id=1")
           if parent is None else connection.execute("SELECT manual_children FROM nodes WHERE node_id=?", (parent,)))
    return bool(row.fetchone()[0])


def set_manual_order(connection: sqlite3.Connection, parent: str | None, manual: bool) -> None:
    if parent is None:
        connection.execute("UPDATE catalog_metadata SET manual_children=? WHERE singleton_id=1", (manual,))
    else:
        connection.execute("UPDATE nodes SET manual_children=? WHERE node_id=?", (manual, parent))
    if not manual:
        connection.execute("UPDATE nodes SET sibling_position=NULL WHERE parent_node_id IS ?", (parent,))


def append_position(connection: sqlite3.Connection, parent: str | None) -> int | None:
    if not manual_order(connection, parent):
        return None
    last = connection.execute(
        "SELECT max(sibling_position) FROM nodes WHERE parent_node_id IS ?", (parent,),
    ).fetchone()[0]
    return (last or 0) + _STEP


@dataclass
class PreviousPlacement:
    """仅保留上次提交的逆操作所需坐标，普通移入无需复制目标分支。"""

    parent: str | None
    manual: bool
    created_folder: str | None = None
    moved: dict[str, tuple[str | None, int | None]] = field(default_factory=dict)
    reindexed: list[tuple[int, str]] = field(default_factory=list)


def branch_positions(connection: sqlite3.Connection, parent: str | None) -> list[tuple[int, str]]:
    return [(row[0], row[1]) for row in connection.execute(
        "SELECT sibling_position, node_id FROM nodes WHERE parent_node_id IS ? ORDER BY sibling_position", (parent,),
    )]


def insertion_positions(
    connection: sqlite3.Connection, previous: PreviousPlacement, anchor: str, *, before: bool,
) -> list[int]:
    """先使用锚点相邻间隔。只有首次切为手动或空间耗尽才重排同级。"""
    moving = list(previous.moved)
    parent = previous.parent
    if previous.manual:
        position = connection.execute("SELECT sibling_position FROM nodes WHERE node_id=?", (anchor,)).fetchone()[0]
        operator, direction = ("<", "DESC") if before else (">", "ASC")
        if all(original == parent for original, _ in previous.moved.values()):
            adjacent = [row[0] for row in connection.execute(
                f"SELECT node_id FROM nodes WHERE parent_node_id IS ? AND sibling_position {operator} ? "
                f"ORDER BY sibling_position {direction} LIMIT ?", (parent, position, len(moving)),
            )]
            if adjacent == (moving[::-1] if before else moving):
                raise RuntimeError("所选项目已在目标位置，无需移动")
        neighbor = connection.execute(
            f"SELECT sibling_position FROM nodes WHERE parent_node_id IS ? AND sibling_position {operator} ? "
            f"AND node_id NOT IN ({','.join('?' for _ in moving)}) ORDER BY sibling_position {direction} LIMIT 1",
            (parent, position, *moving),
        ).fetchone()
        low = (neighbor[0] if neighbor else 0) if before else position
        high = position if before else (neighbor[0] if neighbor else position + _STEP * (len(moving) + 1))
        step = (high - low) // (len(moving) + 1)
        if step:
            return [low + step * index for index in range(1, len(moving) + 1)]
        previous.reindexed = branch_positions(connection, parent)
    else:
        set_manual_order(connection, parent, True)
    original_order = [row[0] for row in connection.execute(
        f"SELECT node_id FROM nodes WHERE parent_node_id IS ? ORDER BY {CHILD_ORDER}", (parent,),
    )]
    siblings = [key for key in original_order if key not in previous.moved]
    start = siblings.index(anchor) + int(not before)
    if not previous.manual and original_order == siblings[:start] + moving + siblings[start:]:
        raise RuntimeError("所选项目已在目标位置，无需移动")
    connection.executemany(
        "UPDATE nodes SET sibling_position=? WHERE node_id=?",
        ((_STEP * (i + 1 + (len(moving) if i >= start else 0)), key) for i, key in enumerate(siblings)),
    )
    return [_STEP * (start + i + 1) for i in range(len(moving))]
