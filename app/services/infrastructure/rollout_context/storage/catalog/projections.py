"""SQLite bounded item projection 的写入和读取。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator, Mapping

from app.domain.itemized.derived_execution import BoundedDerivedText, DerivedTextField
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)

_VISIBLE_TEXT_LIMIT = 64 * 1024
_RECENT_TEXT = (("question", 2048), ("summary", 3072), ("previous_reply", 2048))

_READ_VIEW_TEXT = """
WITH candidate_block AS MATERIALIZED (
    SELECT block_ordinal FROM context_view_text_bounds
    WHERE view_id=:view AND facet=:facet AND first_ordinal<=:cutoff
    ORDER BY first_ordinal DESC LIMIT 1
), selected AS MATERIALIZED (
    SELECT member.item_id FROM candidate_block candidate
    CROSS JOIN context_view_item_blocks refs ON refs.view_id=:view AND refs.block_ordinal=candidate.block_ordinal
    CROSS JOIN context_text_members member ON member.block_id=refs.block_id AND member.facet=:facet
    WHERE member.logical_item_ordinal<=:cutoff
    ORDER BY member.logical_item_ordinal DESC LIMIT 1
)
SELECT selected.item_id, substr(CAST(projection.content AS BLOB), 1, :limit)
FROM candidate_block LEFT JOIN selected ON 1
LEFT JOIN item_projections projection USING(item_id)
"""


def _preview_text_parts(value: object) -> Iterator[str]:
    """从 canonical payload 逐段提取可见文本。

    这是 storage 自己的有界索引投影，不是 LangChain/provider 映射。完整
    payload 仍只由 JSONL 保存；这里不依赖 ``MessageCodec``，索引只消费
    canonical Item，不在存储层重建 LangChain/Provider 消息。
    """
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        block_type = value.get("type")
        if block_type in {"text", "input_text", "output_text"}:
            text = value.get("text")
            if isinstance(text, str):
                yield text
        elif block_type == "refusal":
            refusal = value.get("refusal")
            if isinstance(refusal, str):
                yield "[拒绝]"
                yield refusal
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _preview_text_parts(item)


def canonical_projection_content(item: CanonicalItemRecord) -> str:
    """从唯一正文取得可见文本；投影写入方另行裁剪，不构造消息对象。"""
    return "".join(_projection_text_parts(item))


def _projection_text_parts(item: CanonicalItemRecord) -> Iterator[str]:
    payload = item.payload
    if item.semantic_kind == SemanticKind.TOOL_CALL:
        raw_calls = payload.get("tool_calls") if isinstance(payload, Mapping) else None
        calls = raw_calls if isinstance(raw_calls, list) else [payload]
        separator = ""
        for call in calls:
            if (isinstance(call, Mapping)
                    and isinstance(call.get("name"), str)
                    and call.get("name")):
                yield separator
                yield call["name"]
                separator = ", "
    elif item.semantic_kind == SemanticKind.TOOL_RESULT:
        value = payload.get("content") if isinstance(payload, Mapping) else None
        yield from _preview_text_parts(value)
    elif item.semantic_kind == SemanticKind.COMPACTION_SUMMARY:
        value = payload.get("summary") if isinstance(payload, Mapping) else None
        yield from _preview_text_parts(value)
    elif item.semantic_kind == SemanticKind.USER_INPUT:
        # 审核过的用户输入结构：附件、Skill 等生成块不属于用户正文。
        content = payload.get("content", payload) if isinstance(payload, Mapping) else payload
        for block in content if isinstance(content, (list, tuple)) else (content,):
            metadata = block.get("metadata") if isinstance(block, Mapping) else None
            if isinstance(metadata, Mapping) and metadata.get("origin") == "generated":
                continue
            yield from _preview_text_parts(block)
    elif item.semantic_kind in {
        SemanticKind.ASSISTANT_OUTPUT,
        SemanticKind.REASONING,
        SemanticKind.RUNTIME_NOTICE,
    }:
        yield from _preview_text_parts(payload)


def _projection_bool(value: object, *, field: str) -> int:
    if type(value) is not int or value not in {0, 1}:
        raise RuntimeError(f"{field} 必须是 SQLite boolean 0/1")
    return value


def _decode_item_projection_row(row: tuple[object, ...]) -> dict[str, object]:
    if len(row) != 20:
        raise RuntimeError("item_projections 字段数量不一致")
    (
        item_sequence,
        item_id,
        projection_id,
        semantic_kind,
        payload_kind,
        status,
        turn_id,
        turn_scope,
        message_group_id,
        wire_role,
        content,
        content_length,
        content_truncated,
        has_reasoning,
        has_tool_calls,
        phase,
        content_hash,
        projection_version,
        created_at,
        updated_at,
    ) = row
    item_sequence = strict_non_negative_int(
        item_sequence, field="item_projections.item_sequence"
    )
    if item_sequence == 0:
        raise RuntimeError("item_projections.item_sequence 必须大于 0")
    item_id = strict_text(item_id, field="item_projections.item_id")
    projection_id = strict_text(projection_id, field="item_projections.id")
    if projection_id != item_id:
        raise RuntimeError(f"item_projections.id 与 item_id 不一致: {item_id}")
    semantic_kind = strict_text(
        semantic_kind, field=f"item_projections.semantic_kind:{item_id}"
    )
    if semantic_kind not in {value.value for value in SemanticKind}:
        raise RuntimeError(f"item_projections.semantic_kind 未知: {item_id}")
    payload_kind = strict_text(
        payload_kind, field=f"item_projections.payload_kind:{item_id}"
    )
    if payload_kind not in {value.value for value in PayloadKind}:
        raise RuntimeError(f"item_projections.payload_kind 未知: {item_id}")
    status = strict_text(status, field=f"item_projections.status:{item_id}")
    if status not in {value.value for value in CanonicalItemStatus}:
        raise RuntimeError(f"item_projections.status 未知: {item_id}")
    turn_id = strict_optional_text(turn_id, field=f"item_projections.turn_id:{item_id}")
    turn_scope = strict_optional_text(
        turn_scope, field=f"item_projections.turn_scope:{item_id}"
    )
    if turn_scope is not None and turn_scope not in {
        value.value for value in TurnScope
    }:
        raise RuntimeError(f"item_projections.turn_scope 未知: {item_id}")
    if turn_id is not None and turn_scope is None:
        raise RuntimeError(f"item_projections.turn_id 缺少 turn_scope: {item_id}")
    message_group_id = strict_optional_text(
        message_group_id,
        field=f"item_projections.message_group_id:{item_id}",
    )
    wire_role = strict_optional_text(
        wire_role, field=f"item_projections.wire_role:{item_id}"
    )
    content = strict_text(
        content,
        field=f"item_projections.content:{item_id}",
        allow_empty=True,
    )
    content_length = strict_non_negative_int(
        content_length, field=f"item_projections.content_length:{item_id}"
    )
    content_truncated = _projection_bool(
        content_truncated, field=f"item_projections.content_truncated:{item_id}"
    )
    if (
        content_truncated
        and (len(content) != _VISIBLE_TEXT_LIMIT or content_length <= len(content))
    ) or (not content_truncated and content_length != len(content)):
        raise RuntimeError(f"item_projections.content_length/truncated 不一致: {item_id}")
    has_reasoning = _projection_bool(
        has_reasoning, field=f"item_projections.has_reasoning:{item_id}"
    )
    has_tool_calls = _projection_bool(
        has_tool_calls, field=f"item_projections.has_tool_calls:{item_id}"
    )
    phase = strict_optional_text(phase, field=f"item_projections.phase:{item_id}")
    content_hash = strict_text(
        content_hash, field=f"item_projections.content_hash:{item_id}"
    )
    projection_version = strict_non_negative_int(
        projection_version, field=f"item_projections.projection_version:{item_id}"
    )
    if projection_version == 0:
        raise RuntimeError(f"item_projections.projection_version 必须大于 0: {item_id}")
    created_at = strict_text(created_at, field=f"item_projections.created_at:{item_id}")
    updated_at = strict_text(updated_at, field=f"item_projections.updated_at:{item_id}")
    return {
        "item_sequence": item_sequence,
        "item_id": item_id,
        "id": projection_id,
        "semantic_kind": semantic_kind,
        "payload_kind": payload_kind,
        "status": status,
        "turn_id": turn_id,
        "turn_scope": turn_scope,
        "message_group_id": message_group_id,
        "wire_role": wire_role,
        "content": content,
        "content_length": content_length,
        "content_truncated": content_truncated,
        "has_reasoning": has_reasoning,
        "has_tool_calls": has_tool_calls,
        "phase": phase,
        "content_hash": content_hash,
        "projection_version": projection_version,
        "created_at": created_at,
        "updated_at": updated_at,
    }


class RolloutProjectionMixin:
    """只写入派生 projection，不创建第二份 canonical payload 事实源。"""

    def _view_text_cut(self, connection: sqlite3.Connection) -> tuple[str, int | None] | None:
        view_id = self._active_context_view_id(connection, "")
        if view_id is None:
            return None
        row = connection.execute(
            "SELECT member.logical_item_ordinal FROM (SELECT block_id FROM context_view_item_blocks "
            "WHERE view_id=? ORDER BY block_ordinal DESC LIMIT 1) tail "
            "CROSS JOIN context_membership_items member USING(block_id) "
            "ORDER BY member.logical_item_ordinal DESC LIMIT 1", (view_id,),
        ).fetchone()
        return view_id, None if row is None else row[0]

    def published_fork_text_cut(self, session_id: str, thread_id: str) -> tuple[str, int | None]:
        """首次发布 owner 尚持准入 gate 时，绑定已物化目标的实际成员尾端。"""
        with self.read_connection(session_id, thread_id) as connection:
            cut = self._view_text_cut(connection)
            if cut is None:
                raise RuntimeError("已物化 Fork 缺少目标视图")
            return cut

    def read_bounded_view_text(
        self, session_id: str, thread_id: str, *,
        recent_context: bool, cut: tuple[str, int | None] | None = None,
        required_question_id: str | None = None,
    ) -> BoundedDerivedText | None:
        """在一次读事务中索引定位。指定 cut 时绝不改读 view 的实时尾部。"""
        try:
            with self.read_connection(session_id, thread_id) as connection:
                if cut is not None:
                    view_id, upper = cut
                    if connection.execute("SELECT 1 FROM context_views WHERE view_id=?", (view_id,)).fetchone() is None:
                        raise LookupError(f"冻结的视图不存在: {view_id}")
                else:
                    active = self._view_text_cut(connection)
                    if active is None:
                        return None
                    view_id, upper = active
                if view_id is None or upper is None:
                    return None
                fields = []
                for facet, limit in _RECENT_TEXT if recent_context else _RECENT_TEXT[:1]:
                    row = connection.execute(
                        _READ_VIEW_TEXT, {"view": view_id, "facet": facet, "cutoff": upper, "limit": limit},
                    ).fetchone()
                    if row is not None and (row[0] is None or row[1] is None):
                        raise RuntimeError(f"命名视图的文本定位缺少投影: {view_id}/{facet}/{upper}")
                    text = "" if row is None else row[1].decode("utf-8", errors="ignore").strip()
                    if facet == "question":
                        if required_question_id is not None and (row is None or row[0] != required_question_id):
                            raise RuntimeError(f"命名视图与实际准入正文不一致: {required_question_id}")
                        if not text:
                            return None
                    if text:
                        fields.append(DerivedTextField(name=facet, item_id=row[0], text=text))
                return BoundedDerivedText(view_id=view_id, last_included_ordinal=upper, fields=tuple(fields))
        except RolloutNotMaterializedError:
            if cut is not None:
                raise
            return None

    def _insert_item_projection(
        self,
        connection: sqlite3.Connection,
        item: CanonicalItemRecord,
        commit_recorded_at: str,
    ) -> None:
        """写入 bounded projection；updated_at 取本次提交记录时刻。"""
        # 摘要只保留前缀；逐段累计原始字符数，避免先拼接完整长正文再丢弃。
        parts: list[str] = []
        content_length = 0
        for text in _projection_text_parts(item):
            if content_length < _VISIBLE_TEXT_LIMIT:
                parts.append(text[:_VISIBLE_TEXT_LIMIT - content_length])
            content_length += len(text)
        content = "".join(parts)
        if item.semantic_kind in {SemanticKind.USER_INPUT, SemanticKind.ASSISTANT_OUTPUT, SemanticKind.COMPACTION_SUMMARY} and not content.strip():
            content, content_length = "", 0
        phase = {
            SemanticKind.USER_INPUT: "user_input",
            SemanticKind.ASSISTANT_OUTPUT: "assistant_text",
            SemanticKind.REASONING: "reasoning",
            SemanticKind.TOOL_CALL: "tool_request",
            SemanticKind.TOOL_RESULT: "tool_result",
            SemanticKind.RUNTIME_NOTICE: "runtime_notice",
            SemanticKind.COMPACTION_SUMMARY: "summary",
        }.get(item.semantic_kind)
        result = connection.execute(
            "INSERT INTO item_projections(item_sequence, item_id, id, semantic_kind, payload_kind, status, turn_id, turn_scope, message_group_id, wire_role, content, content_length, content_truncated, has_reasoning, has_tool_calls, phase, content_hash, projection_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item.item_sequence,
                item.item_id,
                item.item_id,
                item.semantic_kind,
                item.payload_kind,
                item.status,
                item.turn_id,
                item.turn_scope,
                item.message_group_id,
                item.wire_role,
                content,
                content_length,
                int(content_length > _VISIBLE_TEXT_LIMIT),
                int(item.semantic_kind == SemanticKind.REASONING),
                int(item.semantic_kind == SemanticKind.TOOL_CALL),
                phase,
                item.content_hash,
                1,
                item.created_at,
                commit_recorded_at,
            ),
        )
        if result.rowcount != 1:
            raise RuntimeError(f"item projection 写入影响行数异常: {item.item_id}")


    def read_item_projections(
        self,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str = "",
        item_ids: Iterable[str] | None = None,
    ) -> list[dict[str, object]]:
        """读取 item 级轻量 projection，不打开 JSONL 正文。"""
        values = tuple(dict.fromkeys(item_ids or ()))
        try:
            with self.read_connection(session_id, thread_id, checkpoint_ns) as connection:
                columns = "ip.item_sequence, ip.item_id, ip.id, ip.semantic_kind, ip.payload_kind, ip.status, ip.turn_id, ip.turn_scope, ip.message_group_id, ip.wire_role, ip.content, ip.content_length, ip.content_truncated, ip.has_reasoning, ip.has_tool_calls, ip.phase, ip.content_hash, ip.projection_version, ip.created_at, ip.updated_at"
                # 身份校验与读取共用本次选中的行，不为读取单条投影审计全部历史。
                query = (
                    f"SELECT {columns}, ic.item_id FROM item_projections AS ip "
                    "LEFT JOIN item_catalog AS ic ON ic.item_id = ip.item_id "
                    "AND ic.item_sequence = ip.item_sequence "
                    "AND ic.semantic_kind = ip.semantic_kind "
                    "AND ic.payload_kind = ip.payload_kind "
                    "AND ic.status = ip.status "
                    "AND ic.turn_id IS ip.turn_id "
                    "AND ic.turn_scope IS ip.turn_scope "
                    "AND ic.message_group_id IS ip.message_group_id "
                    "AND ic.wire_role IS ip.wire_role "
                    "AND ic.content_hash = ip.content_hash "
                    "AND ic.created_at = ip.created_at "
                )
                if values:
                    query += f"WHERE ip.item_id IN ({','.join('?' for _ in values)}) "
                rows = connection.execute(query + "ORDER BY ip.item_sequence", values).fetchall()
                invalid = next((row[1] for row in rows if row[-1] is None), None)
                if invalid is not None:
                    raise RuntimeError(
                        "item projection 与 canonical catalog identity/hash 不一致: "
                        f"{invalid}"
                    )
                if values:
                    found_ids = {
                        strict_text(row[1], field="item_projections.item_id")
                        for row in rows
                    }
                    missing_ids = tuple(
                        item_id for item_id in values if item_id not in found_ids
                    )
                    if missing_ids:
                        raise KeyError(
                            "item projection 缺少请求的 canonical item: "
                            + ",".join(missing_ids)
                        )
        except RolloutNotMaterializedError:
            if values:
                raise KeyError(
                    "item projection 缺少请求的 canonical item: " + ",".join(values)
                ) from None
            return []
        return [_decode_item_projection_row(row[:-1]) for row in rows]
