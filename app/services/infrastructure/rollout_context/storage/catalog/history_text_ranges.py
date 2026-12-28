"""安全投影的原 JSONL 字节位置；不保存正文，不重新决定哪些字段可见。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable
from typing import BinaryIO

from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    read_catalog_body,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    CATALOG_READ_COLUMNS,
    CATALOG_READ_JOINS,
    validate_catalog_read_boundary,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.mapping.itemized.history import compaction_history_fields

_STRING_TOKEN = re.compile(rb'"(?:[^"\\]|\\.)*"')
_GENERATED_FIELDS = frozenset({"role", "kind", "carrier_type", "encrypted_hash", "type"})
# 小记录按 canonical 坐标整行读取，保留行数即可；大记录仍按原字节切片。
INLINE_HISTORY_ITEM_BYTES = 32 * 1024


def summary_history_items(
    connection: sqlite3.Connection, summary_item_id: str, *, checkpoint_ns: str, limit: int = -1,
) -> tuple[str, ...]:
    """沿摘要的直接来源查已登记原文，派生输出没有原文范围。"""
    return tuple(item_id for (item_id,) in connection.execute(
        "WITH RECURSIVE origins(item_id,session_id,thread_id) AS (VALUES (?,NULL,NULL) UNION "
        "SELECT relation.target_id,relation.target_session_id,relation.target_thread_id "
        "FROM origins JOIN item_catalog summary USING(item_id) "
        "JOIN canonical_item_relation_targets relation USING(item_sequence) "
        "WHERE summary.semantic_kind='compaction_summary' AND relation.relation='derived_from' "
        "AND relation.target_kind='canonical_item') "
        "SELECT origins.item_id FROM origins CROSS JOIN item_catalog item USING(item_id) "
        "CROSS JOIN compaction_history_range_index history USING(item_sequence) "
        "WHERE history.checkpoint_ns=? AND history.source_session_id=origins.session_id "
        "AND history.source_thread_id=origins.thread_id UNION ALL "
        "SELECT origins.item_id FROM origins CROSS JOIN compaction_history_range_index history "
        "ON history.detached_item_id=origins.item_id WHERE history.checkpoint_ns=? "
        "AND history.item_sequence IS NULL AND history.source_session_id=origins.session_id "
        "AND history.source_thread_id=origins.thread_id LIMIT ?",
        (summary_item_id, checkpoint_ns, checkpoint_ns, limit),
    ))


def history_line_locators(
    raw: bytes, fields: Iterable[tuple[str, object]], *, header: str,
) -> list[tuple[str, int | None, int | None, bytes | None, int, str | None]]:
    """采用时由已完整校验的原件建立 locator；长文本每行至多1024字符。"""
    tokens: dict[str, int] = {}
    for match in _STRING_TOKEN.finditer(raw):
        tokens.setdefault(json.loads(match[0]), match.start() + 1)
    result = [(header, None, None, None, 0, "")]
    for path, value in fields:
        prefix = f"{path}: "
        if not isinstance(value, str) or not value:
            encoded = canonical_json_text(value).encode("utf-8")
            start = raw.find(encoded)
            if start >= 0:
                result.append((prefix, start, len(encoded), hashlib.sha256(encoded).digest() if len(raw) > INLINE_HISTORY_ITEM_BYTES else None, 0, None))
            else:
                result.append((prefix, None, None, None, 0, encoded.decode("utf-8")))
            continue
        # 安全投影已保留原字符串边界；这里不猜测拼接或读取受保护字段。
        if value in tokens:
            offset = tokens[value]
        else:
            if path.rsplit(".", 1)[-1] in _GENERATED_FIELDS:
                result.append((prefix, None, None, None, 0, canonical_json_text(value)))
                continue
            raise ValueError(f"compaction-history-source-mismatch: 安全字段无法定位原件: {path}")
        for start in range(0, len(value), 1024):
            encoded = canonical_json_text(value[start:start + 1024]).encode("utf-8")[1:-1]
            if raw[offset:offset + len(encoded)] != encoded:
                raise ValueError("compaction-history-source-mismatch: 原件字符串编码与安全片段不一致")
            result.append((prefix, offset, len(encoded), hashlib.sha256(encoded).digest() if len(raw) > INLINE_HISTORY_ITEM_BYTES else None, 1, None))
            offset += len(encoded)
    return result


def read_history_page(
    connection: sqlite3.Connection, stream: BinaryIO, *, checkpoint_ns: str,
    item_id: str, item_sequence: int | None, source_session_id: str, source_thread_id: str,
    line_start: int, line_count: int, first: int, end: int, max_bytes: int,
    source_catalog: sqlite3.Connection | None = None,
) -> list[str]:
    """页读只读取本页 locator 命中的字节；原件完整性在采用时已验证。"""
    catalog = source_catalog if source_catalog is not None else connection
    row = catalog.execute(
        "SELECT item.item_sequence,item.source_revision,item.jsonl_offset,item.jsonl_length,item.payload_length,"
        + CATALOG_READ_COLUMNS + CATALOG_READ_JOINS + "WHERE item.item_id=?", (item_id,),
    ).fetchone()
    if row is None or item_sequence is None:
        raise ValueError(f"detail-unavailable: 压缩原文范围已不可读，line_start={line_start}")
    if row[0] != item_sequence:
        raise ValueError("source-mismatch: 原文 locator 与冻结 Item 序号不一致")
    offset, length = row[2:4]
    validate_catalog_read_boundary(catalog, row[5:], item_id=item_id, offset=offset, length=length,
                                   validated_commits=set(), validated_scopes=set())
    require_historical_scope(catalog, source_session_id, source_thread_id,
                             current_owner=(row[-3], row[-2]))
    if length <= INLINE_HISTORY_ITEM_BYTES:
        stream.seek(offset)
        raw = stream.read(length)
        item = read_catalog_body(
            raw, sequence=item_sequence, item_id=item_id, payload_length=row[4], source_revision=row[1],
        )
        locators = history_line_locators(raw, compaction_history_fields(item),
                                        header=f"[{item.semantic_kind} {item.item_id}]")
        if len(locators) != line_count:
            raise ValueError("compaction-history-source-mismatch: 原文行数与采用时不一致")
        rows = ((ordinal, *locators[ordinal]) for ordinal in range(first, end))
    else:
        raw = None
        rows = connection.execute(
            "SELECT line_ordinal,prefix,source_offset,source_length,source_hash,quoted,literal FROM compaction_history_lines "
            "WHERE checkpoint_ns=? AND line_start=? AND line_ordinal>=? AND line_ordinal<? ORDER BY line_ordinal",
            (checkpoint_ns, line_start, first, end),
        )
    lines: list[str] = []
    used = 0
    expected = first
    for ordinal, prefix, start, count, digest, quoted, literal in rows:
        if ordinal != expected:
            raise ValueError("compaction-history-source-mismatch: 原文行位置索引不连续")
        expected += 1
        size = len(f"{line_start + ordinal}: {prefix}".encode()) + 1
        size += len(literal.encode("utf-8")) if literal is not None else 2 * quoted + count
        if used + size > max_bytes:
            break
        if literal is None:
            if type(start) is not int or type(count) is not int or not 0 <= start < start + count < length:
                raise ValueError("compaction-history-source-mismatch: 原文片段超出已提交 Item")
            if raw is not None:
                chunk = raw[start:start + count]
            else:
                stream.seek(offset + start)
                chunk = stream.read(count)
                if len(chunk) != count or hashlib.sha256(chunk).digest() != digest:
                    raise ValueError("source-mismatch: 原文片段与采用时冻结字节不一致")
            quote = '"' if quoted else ""
            body = quote + chunk.decode("utf-8") + quote
        else:
            body = literal
        lines.append(f"{line_start + ordinal}: {prefix}{body}")
        used += size
    else:
        if expected != end:
            raise ValueError("compaction-history-source-mismatch: 原文行位置索引缺失")
    return lines
