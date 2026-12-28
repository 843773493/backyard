"""不可变成员块页在相同冻结前缀间共用。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from hashlib import sha256
from itertools import groupby
from typing import Literal

from app.core.sqlite_state import load_sql
from app.domain.itemized.hashing import canonical_json_bytes

BLOCKS_PER_PAGE = 8
BlockReference = tuple[int, int, str | None, int | None]
_Database = Literal["main", "frozen"]

_PAGE_FACTS = (
    "MIN(first_context_ordinal),MIN(question_ordinal),MIN(summary_ordinal),MIN(previous_reply_ordinal)"
)
EFFECTIVE_PREFIX_BLOCKS_SQL = load_sql(
    "app.services.infrastructure.rollout_context.storage", "migrations/views/effective_prefix_blocks.sql",
)
_PAGE_COLUMNS = "page_id,first_context_ordinal,question_ordinal,summary_ordinal,previous_reply_ordinal"


def selected_page_sql(block_ordinal: str, owner: str) -> str:
    """用已选中的目录和截止页定位块所在的页。"""
    ordinal = f"{block_ordinal}/{BLOCKS_PER_PAGE}"
    return (
        f"CASE WHEN {ordinal}<{owner}.prefix_end THEN "
        f"(SELECT page_id FROM context_block_page_refs page WHERE page.directory_id={owner}.directory_id "
        f"AND page.page_ordinal={ordinal}) ELSE (SELECT page_id FROM context_block_page_refs tail "
        f"WHERE tail.owner_set={owner}.set_sequence AND tail.page_ordinal={ordinal}) END"
    )


def page_in_set_sql(entry: str, selection: str) -> str:
    """由已定位的块页反查选集，两个分支都按单页主键读取。"""
    return (
        f"{entry}.page_id=(SELECT {selected_page_sql(f'{entry}.block_ordinal', 'page_owner')} "
        f"FROM context_block_sets page_owner WHERE page_owner.set_sequence={selection})"
    )


def selected_pages_backwards(
    connection: sqlite3.Connection, view_id: str, context_cutoff: int,
) -> Iterator[int]:
    """先查冻结末页，再从切点按上下文索引向前找，调用方命中即停止。"""
    rows = connection.execute(
        "WITH selection AS MATERIALIZED ("
        "SELECT sets.set_sequence,sets.directory_id,sets.prefix_end FROM context_views view "
        "JOIN context_block_sets sets ON sets.set_sequence=view.block_set_sequence WHERE view.view_id=:view) "
        "SELECT tail.page_id FROM selection CROSS JOIN context_block_page_refs tail "
        "WHERE tail.owner_set=selection.set_sequence AND tail.first_context_ordinal<=:cutoff "
        "UNION ALL SELECT page_id FROM ("
        "SELECT page_id FROM context_block_page_refs INDEXED BY block_directory_context_cutoff "
        "WHERE directory_id=(SELECT directory_id FROM selection) AND page_ordinal<(SELECT prefix_end FROM selection) "
        "AND first_context_ordinal<=:cutoff ORDER BY first_context_ordinal DESC,page_ordinal DESC)",
        {"view": view_id, "cutoff": context_cutoff},
    )
    for page_id, in rows:
        yield page_id


def _write_directory_page(
    connection: sqlite3.Connection, database: _Database, set_sequence: int, ordinal: int, page_id: int,
) -> None:
    directory, end = connection.execute(
        f"SELECT directory_id,prefix_end FROM {database}.context_block_sets WHERE set_sequence=?", (set_sequence,),
    ).fetchone()
    existing = connection.execute(
        f"SELECT page_id FROM {database}.context_block_page_refs WHERE directory_id=? AND page_ordinal=?",
        (directory, ordinal),
    ).fetchone()
    # 旧的稀疏选集向右扩展时，不得顺带继承别的版本在空隙中的页。
    gap = ordinal > end and connection.execute(
        f"SELECT 1 FROM {database}.context_block_page_refs WHERE directory_id=? "
        "AND page_ordinal>=? AND page_ordinal<? LIMIT 1", (directory, end, ordinal),
    ).fetchone() is not None
    if existing == (page_id,) and not gap:
        return
    # 已冻结到这一页的其他版本继续看原目录。普通末页追加可以直接扩展。
    if directory is None or gap or connection.execute(
        f"SELECT 1 FROM {database}.context_block_sets WHERE directory_id=? AND prefix_end>? "
        "AND set_sequence<>? LIMIT 1", (directory, ordinal, set_sequence),
    ).fetchone() is not None:
        new_directory, = connection.execute(
            f"INSERT INTO {database}.context_block_directories DEFAULT VALUES RETURNING directory_id",
        ).fetchone()
        if end:
            connection.execute(
                f"INSERT INTO {database}.context_block_page_refs(directory_id,page_ordinal,{_PAGE_COLUMNS}) "
                f"SELECT ?,page_ordinal,{_PAGE_COLUMNS} FROM {database}.context_block_page_refs "
                "WHERE directory_id=? AND page_ordinal<?", (new_directory, directory, end),
            )
        connection.execute(
            f"UPDATE {database}.context_block_sets SET directory_id=? WHERE set_sequence=?",
            (new_directory, set_sequence),
        )
        directory = new_directory
    connection.execute(
        f"INSERT INTO {database}.context_block_page_refs(directory_id,page_ordinal,{_PAGE_COLUMNS}) "
        f"SELECT ?,?,?,{_PAGE_FACTS} FROM {database}.context_block_page_entries WHERE page_id=? "
        "ON CONFLICT(directory_id,page_ordinal) WHERE directory_id IS NOT NULL DO UPDATE SET "
        f"({_PAGE_COLUMNS})=(excluded.page_id,excluded.first_context_ordinal,excluded.question_ordinal,"
        "excluded.summary_ordinal,excluded.previous_reply_ordinal)",
        (directory, ordinal, page_id, page_id),
    )


def _write_page_reference(
    connection: sqlite3.Connection, database: _Database, set_sequence: int, ordinal: int, page_id: int,
) -> None:
    tail = connection.execute(
        f"SELECT page_ordinal,page_id FROM {database}.context_block_page_refs WHERE owner_set=?", (set_sequence,),
    ).fetchone()
    if tail is not None and ordinal < tail[0]:
        # 明确修改已冻结的前缀页。对稀疏选集还要把此次补写纳入范围。
        _write_directory_page(connection, database, set_sequence, ordinal, page_id)
        connection.execute(
            f"UPDATE {database}.context_block_sets SET prefix_end=MAX(prefix_end,?) WHERE set_sequence=?",
            (ordinal + 1, set_sequence),
        )
        return
    if tail is not None and ordinal > tail[0]:
        _write_directory_page(connection, database, set_sequence, tail[0], tail[1])
        connection.execute(
            f"UPDATE {database}.context_block_sets SET prefix_end=? WHERE set_sequence=?", (tail[0] + 1, set_sequence),
        )
    connection.execute(
        f"INSERT INTO {database}.context_block_page_refs(owner_set,page_ordinal,{_PAGE_COLUMNS}) "
        f"SELECT ?,?,?,{_PAGE_FACTS} FROM {database}.context_block_page_entries WHERE page_id=? "
        "ON CONFLICT(owner_set) WHERE owner_set IS NOT NULL DO UPDATE SET "
        f"(page_ordinal,{_PAGE_COLUMNS})=(excluded.page_ordinal,excluded.page_id,"
        "excluded.first_context_ordinal,excluded.question_ordinal,excluded.summary_ordinal,excluded.previous_reply_ordinal)",
        (set_sequence, ordinal, page_id, page_id),
    )


def publish_block_pages(
    connection: sqlite3.Connection, set_sequence: int, references: Iterable[BlockReference],
    *, database: _Database = "main",
) -> None:
    """按页发布已有块和回退边界。调用方按 block_ordinal 提供有序引用。"""
    for page_ordinal, page_refs in groupby(references, key=lambda row: row[0] // BLOCKS_PER_PAGE):
        rows = list(page_refs)
        key = sha256(canonical_json_bytes([list(ref) for ref in rows])).digest()
        inserted = connection.execute(
            f"INSERT INTO {database}.context_block_pages(content_key) VALUES (?) "
            "ON CONFLICT(content_key) DO NOTHING RETURNING page_id", (key,),
        ).fetchone()
        if inserted is not None:
            page_id = inserted[0]
            connection.executemany(
                f"INSERT INTO {database}.context_block_page_entries SELECT ?,?,?,?, ?,"
                f"(SELECT MIN(context_ordinal) FROM {database}.context_membership_items member "
                "WHERE member.block_id=reference.block_id AND member.visible=1 AND member.context_selected=1),"
                f"(SELECT first_ordinal FROM {database}.context_block_text_bounds WHERE block_id=reference.block_id AND facet='question'),"
                f"(SELECT first_ordinal FROM {database}.context_block_text_bounds WHERE block_id=reference.block_id AND facet='summary'),"
                f"(SELECT first_ordinal FROM {database}.context_block_text_bounds WHERE block_id=reference.block_id AND facet='previous_reply') "
                "FROM (SELECT ? AS block_id) reference",
                ((page_id, *ref, ref[1]) for ref in rows),
            )
        else:
            page_id, = connection.execute(
                f"SELECT page_id FROM {database}.context_block_pages WHERE content_key=?", (key,),
            ).fetchone()
        _write_page_reference(connection, database, set_sequence, page_ordinal, page_id)


def update_block_pages(
    connection: sqlite3.Connection, set_sequence: int, updates: Iterable[BlockReference],
) -> None:
    """复制发生变化的页。原冻结视图继续引用旧页。"""
    replaced_blocks: set[int] = set()
    for page_ordinal, page_updates in groupby(updates, key=lambda row: row[0] // BLOCKS_PER_PAGE):
        rows = {row[0]: row for row in connection.execute(
            "SELECT entry.block_ordinal,entry.block_id,entry.rewind_root_headers_json,entry.rewind_root_headers_control_sequence "
            "FROM context_block_set_pages pages CROSS JOIN context_block_page_entries entry USING(page_id) "
            "WHERE set_sequence=? AND page_ordinal=?",
            (set_sequence, page_ordinal),
        )}
        for entry in page_updates:
            old = rows.get(entry[0])
            if old is not None and old[1] != entry[1]:
                replaced_blocks.add(old[1])
            rows[entry[0]] = entry
        publish_block_pages(connection, set_sequence, sorted(rows.values()))
    # 只以刚被替换的块为候选。冻结页仍引用的块留在原位。
    if replaced_blocks:
        candidates = canonical_json_bytes(sorted(replaced_blocks)).decode()
        orphaned = (
            "SELECT value FROM json_each(?) candidate WHERE NOT EXISTS ("
            "SELECT 1 FROM context_block_page_entries entry WHERE entry.block_id=candidate.value)"
        )
        connection.execute(f"DELETE FROM context_membership_items WHERE block_id IN ({orphaned})", (candidates,))
        connection.execute(f"DELETE FROM context_membership_blocks WHERE block_id IN ({orphaned})", (candidates,))
