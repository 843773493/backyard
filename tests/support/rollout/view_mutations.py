"""局部索引装具与损坏注入；不替代产品执行/fork入口，也不改写其它view的共享块。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    publish_block_pages,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    BLOCK_SIZE,
    COLUMNS,
    store_block,
)


def insert_unreadable_layout_items(connection: sqlite3.Connection, item_ids: Iterable[str]) -> None:
    """给规模探针创建真实索引键；越界读取探针正文时立即失败。"""
    first, = connection.execute("SELECT MIN(COALESCE(MIN(item_sequence),0),0)-1 FROM item_catalog").fetchone()
    projection = (
        '{"extensions":{},"projection_group":null,"projection_identity":null,'
        '"tool_result_evidence":null,"source_manifest":null,"provenance_relations":[]}'
    )
    connection.executemany(
        "INSERT INTO item_catalog(item_sequence,item_id,semantic_kind,payload_kind,status,producer_ref_json,"
        "content_hash,jsonl_offset,jsonl_length,created_at,projection_manifest_json) "
        "VALUES (?,?,'assistant_output','text','completed','{}','unreadable',-1,1,'2026-01-01T00:00:00Z',?)",
        ((first - index, item_id, projection) for index, item_id in enumerate(item_ids)),
    )


def mutate_view_members(
    connection: sqlite3.Connection, statement: str, parameters: tuple[object, ...] = (),
) -> sqlite3.Cursor:
    """先对测试用临时关系执行原SQL，再以私有块注入结果；允许故意损坏唯一坐标。"""
    if "context_view_items" not in statement:
        return connection.execute(statement, parameters)
    connection.execute("CREATE TEMP TABLE injected_view_members AS SELECT * FROM context_view_items")
    try:
        result = connection.execute(statement.replace("context_view_items", "injected_view_members"), parameters)
        views = connection.execute(
            "SELECT view_id FROM context_view_item_blocks UNION SELECT view_id FROM injected_view_members",
        ).fetchall()
        for (view_id,) in views:
            members = [tuple(row) for row in connection.execute(
                f"SELECT {COLUMNS} FROM injected_view_members WHERE view_id=? ORDER BY logical_item_ordinal,item_id",
                (view_id,),
            )]
            sequence, = connection.execute(
                "INSERT INTO context_block_sets DEFAULT VALUES RETURNING set_sequence",
            ).fetchone()
            connection.execute("UPDATE context_views SET block_set_sequence=? WHERE view_id=?", (sequence, view_id))
            publish_block_pages(connection, sequence, (
                (index // BLOCK_SIZE, store_block(connection, members[index:index + BLOCK_SIZE]), None, None)
                for index in range(0, len(members), BLOCK_SIZE)
            ))
    finally:
        connection.execute("DROP TABLE injected_view_members")
    return result


def mutate_view_members_many(connection: sqlite3.Connection, statement: str, parameters: list[tuple[object, ...]]) -> None:
    for values in parameters:
        mutate_view_members(connection, statement, values)
