"""单次选集内隔离不可用正文。提交和可见性只取原 owner 已确认的事实。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import BinaryIO, Literal, NamedTuple

from app.domain.itemized.errors import FormatDispatchError
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    read_catalog_body,
    validate_catalog_projection,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    resolve_summary,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    ItemPreview,
    item_preview,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
)


class ItemReadGap(NamedTuple):
    item_id: str
    item_sequence: int | None
    reason: Literal["missing_catalog", "invalid_record", "invalid_locator", "invalid_projection"]


class AvailableItems(NamedTuple):
    items: tuple[CanonicalItemRecord, ...]
    gaps: tuple[ItemReadGap, ...]


class DerivedRepair(NamedTuple):
    item: CanonicalItemRecord
    commit_id: int
    offset: int
    length: int
    locator_changed: bool
    preview: ItemPreview | None
    final_at: str | None


def _committed_locators(
    connection: sqlite3.Connection, stream: BinaryIO, commit: Sequence[int],
) -> dict[int, tuple[int, int]]:
    """一个损坏提交最多复核一次。只核对成员序号和分隔符，不解析或提升相邻行。"""
    commit_id, start, end, count = commit
    members = connection.execute(
        "SELECT item_sequence FROM item_catalog WHERE commit_id=? ORDER BY item_sequence", (commit_id,),
    ).fetchall()
    if len(members) != count:
        return {}
    if count == 1:
        return {members[0][0]: (start, end - start)}
    stream.seek(start)
    result = {}
    for (sequence,) in members:
        offset = stream.tell()
        # 限制单次分配。换行损坏不能让查找越过本次提交。
        while True:
            remaining = end - stream.tell()
            if remaining <= 0:
                return {}
            part = stream.readline(min(remaining, 65536))
            if not part:
                raise OSError("rollout JSONL 在已提交范围内提前结束")
            if part.endswith(b"\n"):
                break
        result[sequence] = offset, stream.tell() - offset
    return result if stream.tell() == end else {}


def read_catalog_entry(
    connection: sqlite3.Connection,
    stream: BinaryIO,
    *,
    sequence: int,
    item_id: str,
    payload_length: int,
    source_revision: str | None,
    offset: int,
    length: int,
    manifest: str,
    tool_call_id: str | None,
    relations: Sequence[tuple[object, ...]],
    commit: Sequence[int],
    preview: tuple[object, ...] | None,
    final_at: str | None,
    identity: tuple[object, ...] | None,
    repairs: list[DerivedRepair],
    locators: dict[int, dict[int, tuple[int, int]]],
    max_item_bytes: int | None = None,
) -> CanonicalItemRecord | ItemReadGap:
    """精确读取与可用读取共用校验；仅后者会提供展示索引并接收缺口。"""
    commit_id, start, end, _count = commit

    def read_body(at: int, size: int) -> CanonicalItemRecord:
        stream.seek(at)
        raw = stream.read(size)
        if len(raw) != size:
            raise OSError(f"item JSONL locator 长度不足: {item_id}")
        return read_catalog_body(
            raw, sequence=sequence, item_id=item_id, payload_length=payload_length,
            source_revision=source_revision,
        )

    locator_changed = False
    try:
        strict_non_negative_int(offset, field=f"item_catalog.jsonl_offset: {item_id}")
        strict_non_negative_int(length, field=f"item_catalog.jsonl_length: {item_id}")
        if not start <= offset < offset + length <= end:
            raise RuntimeError(f"storage commit 的 item catalog offset 不在已提交边界内: item_id={item_id}")
        item = read_body(offset, length)
    except FormatDispatchError:
        raise
    except (RuntimeError, ValueError, TypeError):
        if preview is None:
            raise
        if commit_id not in locators:
            locators[commit_id] = _committed_locators(connection, stream, commit)
        locator = locators[commit_id].get(sequence)
        if locator is None:
            return ItemReadGap(item_id, sequence, "invalid_locator")
        if locator == (offset, length):
            return ItemReadGap(item_id, sequence, "invalid_record")
        offset, length = locator
        try:
            item = read_body(offset, length)
        except FormatDispatchError:
            raise
        except (RuntimeError, ValueError, TypeError):
            return ItemReadGap(item_id, sequence, "invalid_locator")
        locator_changed = True
    try:
        validate_catalog_projection(
            item, connection=connection, projection_manifest_json=manifest,
            tool_call_id=strict_optional_text(tool_call_id, field="item_catalog.tool_call_id"),
            relation_rows=relations,
        )
        if item.semantic_kind == "compaction_summary":
            item = resolve_summary(connection, stream, item, length=length, max_item_bytes=max_item_bytes)
    except (RuntimeError, ValueError, TypeError, KeyError):
        if preview is None:
            raise
        return ItemReadGap(item_id, sequence, "invalid_projection")
    if preview is not None:
        if identity != (item.turn_id, item.semantic_kind, item.payload_kind, item.status, item.turn_scope, item.message_group_id):
            return ItemReadGap(item_id, sequence, "invalid_projection")
        # JSONL 追加后，终态收敛会把实际终答标为 final_answer。以同一快照的 Turn 为准。
        expected = item_preview(item, length, final_answer=final_at is not None)
        replacement = expected if preview != expected else None
        if locator_changed or replacement is not None:
            repairs.append(DerivedRepair(item, commit_id, offset, length, locator_changed, replacement, final_at))
    return item


def repair_scope(connection: sqlite3.Connection, checkpoint_ns: str) -> tuple[object, ...]:
    """发布前用相同查询复核物理归属、格式、提交范围与当前分支。"""
    row = connection.execute(
        "SELECT m.session_id,m.thread_id,m.rollout_id,m.schema_version,m.rollout_format_version,"
        "m.last_commit_id,m.committed_jsonl_offset,m.last_item_sequence,n.projection_epoch,"
        "n.active_branch_id,b.head_view_id FROM database_meta m "
        "JOIN checkpoint_namespace_state n ON n.checkpoint_ns=? JOIN branches b ON b.branch_id=n.active_branch_id "
        "WHERE m.singleton_id=1 AND m.database_state='active'", (checkpoint_ns,),
    ).fetchone()
    if row is None:
        raise RuntimeError("recovery_required: 派生索引重建缺少活动分支或提交范围")
    return row
