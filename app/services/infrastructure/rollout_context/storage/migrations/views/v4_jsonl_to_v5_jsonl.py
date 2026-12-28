"""在原 Rollout 升级事务内迁移大 Item 的压缩原文行内坐标。"""

import sqlite3
from itertools import zip_longest

from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.history_text_ranges import (
    INLINE_HISTORY_ITEM_BYTES,
    history_line_locators,
)
from app.services.mapping.itemized.history import compaction_history_fields


def rebase_history_lines(
    connection: sqlite3.Connection, item: CanonicalItemRecord, raw: bytes, encoded: bytes,
) -> None:
    """只重定位有本地原件的范围，不能从同名 Item 猜测旧 Fork 缺失的来源。"""
    if len(raw) <= INLINE_HISTORY_ITEM_BYTES:
        return
    ranges = connection.execute(
        "SELECT checkpoint_ns,line_start,line_count FROM compaction_history_range_index "
        "WHERE item_sequence=? AND checkpoint_ns IN (SELECT checkpoint_ns FROM checkpoint_namespace_state)",
        (item.item_sequence,),
    ).fetchall()
    if not ranges:
        return
    fields = tuple(compaction_history_fields(item))
    header = f"[{item.semantic_kind} {item.item_id}]"
    before = history_line_locators(raw, fields, header=header)
    after = history_line_locators(encoded, fields, header=header)
    for namespace, start, count in ranges:
        lines = connection.execute(
            "SELECT line_ordinal,prefix,source_offset,source_length,source_hash,quoted,literal "
            "FROM compaction_history_lines WHERE checkpoint_ns=? AND line_start=? ORDER BY line_ordinal",
            (namespace, start),
        )
        expected = ((index, *locator) for index, locator in enumerate(before))
        if len(before) != count or len(after) != count or any(
            row != locator for row, locator in zip_longest(map(tuple, lines), expected)
        ):
            raise ValueError(f"compaction-history-source-mismatch: v4 原文行坐标不一致: {item.item_id}")
        if len(encoded) <= INLINE_HISTORY_ITEM_BYTES:
            connection.execute(
                "DELETE FROM compaction_history_lines WHERE checkpoint_ns=? AND line_start=?", (namespace, start),
            )
        else:
            connection.executemany(
                "UPDATE compaction_history_lines SET source_offset=?,source_length=?,source_hash=?,literal=? "
                "WHERE checkpoint_ns=? AND line_start=? AND line_ordinal=?",
                ((offset, size, digest, literal, namespace, start, ordinal)
                 for ordinal, (_, offset, size, digest, _, literal) in enumerate(after)),
            )
