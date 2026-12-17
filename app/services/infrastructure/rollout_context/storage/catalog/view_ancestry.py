"""context view 的父链读取与 jump 写入；只消费指定 view 的祖先。"""

from __future__ import annotations

import sqlite3

from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_optional_text,
    strict_text,
)


def read_view_ancestry(connection: sqlite3.Connection, view_id: str) -> list[str]:
    """沿主键读取一次父链；UNION 让成环输入收敛，再明确报告环或缺失父节点。"""
    rows = connection.execute(
        "WITH RECURSIVE ancestry(view_id,parent_view_id) AS ("
        "SELECT view_id,parent_view_id FROM context_views WHERE view_id=? "
        "UNION "
        "SELECT parent.view_id,parent.parent_view_id FROM context_views parent "
        "JOIN ancestry child ON parent.view_id=child.parent_view_id) "
        "SELECT view_id,parent_view_id FROM ancestry",
        (view_id,),
    )
    parents = {
        strict_text(row[0], field="context_views.view_id"): strict_optional_text(
            row[1], field="context_views.parent_view_id",
        )
        for row in rows
    }
    if view_id not in parents:
        raise RuntimeError(f"context view 不存在: {view_id}")
    chain: list[str] = []
    visited: set[str] = set()
    current: str | None = view_id
    while current is not None:
        if current in visited:
            raise RuntimeError(f"context view 父链成环: {view_id}")
        visited.add(current)
        chain.append(current)
        parent = parents[current]
        if parent is not None and parent not in parents:
            raise RuntimeError(f"context view 引用不存在的 parent: {current} -> {parent}")
        current = parent
    return chain


def is_view_ancestor(connection: sqlite3.Connection, ancestor_id: str, view_id: str) -> bool:
    """按深度使用每个 view 的一个跳点；查找成本随父链深度对数增长。"""
    target = connection.execute(
        "SELECT creation_sequence,lineage_depth FROM context_views WHERE view_id=?", (ancestor_id,),
    ).fetchone()
    if target is None:
        raise ValueError(f"source-mismatch: 冻结来源 view 已缺失: {ancestor_id}")
    cursor = connection.execute(
        "SELECT creation_sequence,lineage_depth,parent_view_id,lineage_skip_sequence "
        "FROM context_views WHERE view_id=?", (view_id,),
    ).fetchone()
    if cursor is None:
        raise ValueError(f"source-mismatch: 当前来源 view 已缺失: {view_id}")
    while cursor[1] > target[1] and cursor[0] > target[0]:
        sequence, depth, parent, skip = cursor
        next_view = connection.execute(
            "SELECT creation_sequence,lineage_depth,parent_view_id,lineage_skip_sequence "
            "FROM context_views WHERE creation_sequence=? AND lineage_depth>=?", (skip, target[1]),
        ).fetchone()
        if next_view is None:
            next_view = connection.execute(
                "SELECT creation_sequence,lineage_depth,parent_view_id,lineage_skip_sequence "
                "FROM context_views WHERE view_id=?", (parent,),
            ).fetchone()
            if next_view is None or next_view[1] != depth - 1:
                raise RuntimeError(f"context view parent 深度非法: {view_id}/{sequence}")
        if next_view[0] >= sequence or next_view[1] >= depth:
            raise RuntimeError(f"context view jump 非法: {view_id}/{sequence}")
        cursor = next_view
    return cursor[:2] == target


def store_view_lineage(connection: sqlite3.Connection, view_id: str) -> None:
    """将父节点的两段等长跳跃合为一段，否则只跳到父节点。"""
    cursor = connection.execute(
        "UPDATE context_views AS child "
        "SET lineage_depth=parent.lineage_depth+1, lineage_skip_sequence=CASE "
        "WHEN parent.lineage_depth-first.lineage_depth=first.lineage_depth-second.lineage_depth "
        "THEN second.creation_sequence ELSE parent.creation_sequence END "
        "FROM context_views AS parent "
        "LEFT JOIN context_views AS first ON first.creation_sequence=parent.lineage_skip_sequence "
        "LEFT JOIN context_views AS second ON second.creation_sequence=first.lineage_skip_sequence "
        "WHERE child.view_id=? AND child.parent_view_id=parent.view_id "
        "AND parent.creation_sequence<child.creation_sequence "
        "AND (parent.lineage_depth>0 OR parent.parent_view_id IS NULL)", (view_id,),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"context view 引用不存在或顺序非法的 parent: {view_id}")


def validate_view_lineage(connection: sqlite3.Connection, view_id: str) -> None:
    """沿原父边独立重建跳点预期，用于显式完整校验。"""
    ancestors = read_view_ancestry(connection, view_id)
    expected: dict[int, tuple[int, int | None]] = {}
    parent: int | None = None
    for depth, current in enumerate(reversed(ancestors)):
        sequence, actual_depth, actual_skip = connection.execute(
            "SELECT creation_sequence,lineage_depth,lineage_skip_sequence "
            "FROM context_views WHERE view_id=?", (current,),
        ).fetchone()
        skip = parent
        if (
            parent is not None
            and (first := expected[parent][1]) is not None
            and (second := expected[first][1]) is not None
            and depth - 1 - expected[first][0] == expected[first][0] - expected[second][0]
        ):
            skip = second
        if actual_depth != depth or (actual_skip is not None and actual_skip >= sequence) or actual_skip != skip:
            raise RuntimeError(f"context view jump 非法: {current}/{actual_depth}/{actual_skip}")
        expected[sequence] = depth, skip
        parent = sequence
