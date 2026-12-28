"""校验 canonical JSONL 与 catalog 的 manifest，不执行回填或修复。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar

from cachetools import LRUCache

from app.domain.itemized.enums import SemanticKind
from app.domain.itemized.errors import FormatDispatchError, ItemSchemaError
from app.domain.itemized.identity.item_projection import ItemProjectionManifest
from app.domain.itemized.identity.model_source import MODEL_SOURCE_EXTENSION
from app.domain.itemized.records import (
    CANONICAL_ITEM_FORMAT_VERSION,
    CanonicalItemRecord,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_revisions import (
    validate_message_revision_source,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_text,
)

_BODY_VALIDATION_MAX_BYTES = 8 * 1024 * 1024
_BODY_VALIDATION_MAX_ENTRIES = 4096
_BodyValidationKey = tuple[bytes, int, str, int, str | None]
_BodyValidationValue = tuple[bytes, CanonicalItemRecord]
_body_validation_scope: ContextVar[tuple[LRUCache[_BodyValidationKey, _BodyValidationValue], int] | None] = (
    ContextVar("catalog_body_validation_scope", default=None)
)


@contextmanager
def catalog_body_validation_scope(
    *, max_bytes: int = _BODY_VALIDATION_MAX_BYTES, max_entries: int = _BODY_VALIDATION_MAX_ENTRIES,
    reuse_existing: bool = False,
) -> Iterator[None]:
    """单次操作复用相同字节的成功校验；借用外层时沿用其容量与生命周期。"""
    if type(max_bytes) is not int or type(max_entries) is not int:
        raise TypeError(
            "正文校验作用域的字节和条目上限必须是严格整数: "
            f"max_bytes={max_bytes!r}, max_entries={max_entries!r}"
        )
    if max_bytes <= 0 or max_entries <= 0:
        raise ValueError("正文校验作用域的字节和条目上限必须大于 0")
    if max_bytes > _BODY_VALIDATION_MAX_BYTES or max_entries > _BODY_VALIDATION_MAX_ENTRIES:
        raise ValueError("正文校验作用域不能超过硬上限：8MiB / 4096 条")
    if reuse_existing and _body_validation_scope.get() is not None:
        yield
        return
    successful: LRUCache[_BodyValidationKey, _BodyValidationValue] = LRUCache(
        maxsize=max_bytes, getsizeof=lambda value: len(value[0]),
    )
    token = _body_validation_scope.set((successful, max_entries))
    try:
        yield
    finally:
        _body_validation_scope.reset(token)
        successful.clear()


def catalog_projection_manifest(manifest: dict[str, object]) -> str:
    """历史只消费模型显示名；续聊和来源授权从 canonical Item 取得完整来源。"""
    extensions = dict(manifest["extensions"])
    source = extensions.pop(MODEL_SOURCE_EXTENSION, None)
    if isinstance(source, Mapping) and isinstance(value := source.get("value"), Mapping) and "model" in value:
        extensions[MODEL_SOURCE_EXTENSION] = {**source, "value": {"model": value["model"]}}
    return canonical_json_text({**manifest, "extensions": extensions})


def encode_item_projection(item: CanonicalItemRecord) -> str:
    manifest = item.projection_manifest()
    if item.semantic_kind == SemanticKind.COMPACTION_SUMMARY:
        manifest["provenance_relations"] = [
            relation.to_dict() for relation in item.provenance_relations if relation.relation == "replaces"
        ]
    return catalog_projection_manifest(manifest)


def validate_catalog_projection(
    item: CanonicalItemRecord,
    *,
    connection: sqlite3.Connection,
    projection_manifest_json: str,
    tool_call_id: str | None,
    relation_rows: Sequence[tuple[object, ...]],
    encode_manifest: Callable[[CanonicalItemRecord], str] = encode_item_projection,
) -> None:
    """所有正文读取入口共用 typed 镜像与有序关系索引校验。"""
    # JSONL item 已完成 typed 校验；直接比较其 JCS 镜像，失败时才解析目录以保留格式诊断。
    if encode_manifest(item) != projection_manifest_json:
        ItemProjectionManifest.from_dict(json.loads(projection_manifest_json))
        raise RuntimeError(f"item catalog 与 JSONL typed projection manifest 不一致: {item.item_id}")
    if tool_call_id != item.tool_call_id:
        raise RuntimeError(f"item catalog 与 JSONL tool_call_id 不一致: {item.item_id}")
    expected = [
        (ordinal, relation.relation, relation.to_dict())
        for ordinal, relation in enumerate(item.provenance_relations)
    ]
    if [(ordinal, relation, json.loads(target)) for ordinal, relation, target in relation_rows] != expected:
        raise RuntimeError(f"item relation index 与 canonical typed relations 不一致: {item.item_id}")
    if item.projection_group is None or item.projection_group.ordinal == item.projection_group.size - 1:
        validate_message_revision_source(connection, item)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("JSONL 对象包含重复字段")
    return value


def read_catalog_body(
    raw: bytes,
    *,
    sequence: int,
    item_id: str,
    payload_length: int,
    source_revision: str | None,
) -> CanonicalItemRecord:
    """在同一读取范围按实际字节和定位复用已校验的不可变 Item。"""
    key = (raw, sequence, item_id, payload_length, source_revision)
    scope = _body_validation_scope.get()
    cached = scope[0].get(key) if scope is not None else None
    if cached is not None:
        return cached[1]
    try:
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except ValueError as error:
        raise RuntimeError(f"canonical item JSONL 无法解码: item_id={item_id}") from error
    if not isinstance(envelope, Mapping):
        raise TypeError(f"canonical item envelope 非 object: item_id={item_id}")
    if "format_version" in envelope and (
        type(envelope["format_version"]) is not int or envelope["format_version"] != CANONICAL_ITEM_FORMAT_VERSION
    ):
        raise FormatDispatchError(f"canonical item JSONL format_version 不一致: item_id={item_id}")
    # 保留物理行边界，拒绝拼接、截断与重复键；不重新编码整份正文。
    if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise RuntimeError(f"canonical item JSONL 行边界无效: item_id={item_id}")
    if (
        envelope.get("format_version") != CANONICAL_ITEM_FORMAT_VERSION
        or envelope.get("record_type") != "item"
        or envelope.get("item_sequence") != sequence
        or envelope.get("item_id") != item_id
    ):
        raise RuntimeError(f"canonical item catalog 与 JSONL identity 不一致: item_id={item_id}")
    try:
        item = CanonicalItemRecord.from_dict(envelope)
    except (KeyError, ItemSchemaError, TypeError, ValueError) as error:
        raise RuntimeError(f"canonical item JSONL schema/content 非法: item_id={item_id}") from error
    if payload_length != item.payload_length:
        raise RuntimeError(f"item catalog 与 JSONL payload_length 不一致: {item_id}")
    if source_revision != item.source_revision:
        raise RuntimeError(f"item catalog 与 JSONL source_revision 不一致: {item_id}")
    if scope is not None:
        successful, max_entries = scope
        if len(raw) <= successful.maxsize:
            while len(successful) >= max_entries:
                successful.popitem()
            successful[key] = (raw, item)
    return item


def validate_projection_membership(connection: sqlite3.Connection, *, schema_version: int) -> None:
    """完整审计 projection 的 catalog 归属及全部 view 的成员坐标与顺序。"""
    # v26 的有序迁移直接用旧 rowid 初始化创建顺序。
    sequence = "creation_sequence" if schema_version >= 26 else "rowid"
    invalid_parent = connection.execute(
        "SELECT child.view_id,child.parent_view_id FROM context_views child "
        "LEFT JOIN context_views parent ON parent.view_id=child.parent_view_id "
        "WHERE child.parent_view_id IS NOT NULL AND "
        f"(parent.view_id IS NULL OR parent.{sequence}>=child.{sequence}) LIMIT 1",
    ).fetchone()
    if invalid_parent is not None:
        raise RuntimeError(f"context view parent 非法或成环: {invalid_parent[0]} -> {invalid_parent[1]}")
    _validate_context_view_orders(connection)
    # 旧 schema 只在停写迁移的校验中核对冗余身份。
    identity = " AND c.item_id=p.item_id" if schema_version < 52 else ""
    orphan = connection.execute(
        "SELECT p.item_sequence FROM item_projections p LEFT JOIN item_catalog c "
        "ON c.item_sequence=p.item_sequence" + identity + " WHERE c.item_sequence IS NULL LIMIT 1"
    ).fetchone()
    if orphan is not None:
        raise RuntimeError(
            f"item projection 与 canonical catalog membership 不一致: "
            f"orphan={orphan}"
        )


def _validate_context_view_orders(connection: sqlite3.Connection) -> None:
    """拒绝缺失、重复或互相冲突的既有 view membership 坐标。"""
    # 一次审计全部 view，避免 initialize 被写入方反复调用时逐 view 重做查询。
    # 普通分页只检查消费到的成员和顺序；未读旧历史留到恢复或显式完整校验。
    invalid_coordinate = connection.execute(
        "SELECT view_id, item_id FROM context_view_items "
        "WHERE (typeof(logical_item_ordinal) != 'integer' OR logical_item_ordinal < 0) "
        "LIMIT 1",
    ).fetchone()
    if invalid_coordinate is not None:
        raise RuntimeError(
            "context view projection integrity error: logical_item_ordinal 非法 "
            f"view_id={invalid_coordinate[0]}, item_id={invalid_coordinate[1]}"
        )

    duplicate_coordinate = connection.execute(
        "SELECT view_id, logical_item_ordinal FROM context_view_items "
        "GROUP BY view_id, logical_item_ordinal HAVING COUNT(*) > 1 LIMIT 1",
    ).fetchone()
    if duplicate_coordinate is not None:
        raise RuntimeError(
            "context view projection integrity error: logical_item_ordinal 重复 "
            f"view_id={duplicate_coordinate[0]}, ordinal={duplicate_coordinate[1]}"
        )

    unknown_membership = connection.execute(
        "SELECT item_id, source_kind FROM context_view_items "
        "WHERE source_kind NOT IN ('canonical', 'display_only') LIMIT 1",
    ).fetchone()
    if unknown_membership is not None:
        raise RuntimeError(
            "context view item source_kind 未注册: "
            f"{strict_text(unknown_membership[1], field='context_view_items.source_kind')}"
        )

    # 一次展开根成员。逐 Turn 左连接完整的共享目录视图会重复查找同一份历史。
    invalid_root = connection.execute(
        """
        WITH root_members AS MATERIALIZED (
            SELECT member.view_id,member.item_id,member.source_kind,member.logical_item_ordinal
            FROM context_view_items member
            CROSS JOIN item_catalog root ON root.item_id=member.item_id
            WHERE root.semantic_kind IN ('user_input','task_input') AND root.turn_scope='turn_root'
                AND root.status='completed'
        ), turn_roots AS MATERIALIZED (
            SELECT cvt.view_id,cvt.turn_id,cvt.logical_turn_ordinal,cvt.root_input_item_id,
                root.item_id AS canonical_root,member.source_kind,member.logical_item_ordinal AS root_ordinal
            FROM context_view_turns cvt
            JOIN turn_records canonical_turn ON canonical_turn.turn_id=cvt.turn_id
            JOIN item_catalog root ON root.item_id=canonical_turn.root_input_item_id
            LEFT JOIN root_members member ON member.view_id=cvt.view_id AND member.item_id=root.item_id
            WHERE root.turn_id=canonical_turn.turn_id AND root.semantic_kind IN ('user_input','task_input')
                AND root.turn_scope='turn_root' AND root.status='completed'
        ), ordered AS (
            SELECT view_id,turn_id,logical_turn_ordinal,root_ordinal,
                LAG(root_ordinal) OVER (PARTITION BY view_id ORDER BY logical_turn_ordinal) AS previous_root
            FROM turn_roots WHERE source_kind='canonical' AND root_input_item_id=canonical_root
        )
        SELECT view_id,turn_id,logical_turn_ordinal,root_ordinal,NULL,
            CASE WHEN source_kind IS NULL THEN 'Turn root 缺少 view membership'
                ELSE 'Turn root 不是 canonical member' END
        FROM turn_roots WHERE source_kind IS NOT 'canonical'
        UNION ALL
        SELECT view_id,turn_id,logical_turn_ordinal,root_ordinal,previous_root,
            'Turn root membership 顺序与 Turn ordinal 冲突'
        FROM ordered WHERE root_ordinal<=previous_root LIMIT 1
        """,
    ).fetchone()
    if invalid_root is not None:
        view_id, turn_id, turn_ordinal, root_ordinal, previous_root, reason = invalid_root
        detail = (
            f", turn_ordinal={turn_ordinal}, root_ordinal={root_ordinal}, previous_root_ordinal={previous_root}"
            if previous_root is not None else ""
        )
        raise RuntimeError(f"context view projection integrity error: {reason} view_id={view_id}, turn_id={turn_id}{detail}")
