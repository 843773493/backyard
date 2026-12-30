"""SQLite bounded item projection 的写入和读取。"""

from __future__ import annotations

import json
import sqlite3
from codecs import utf_8_decode
from collections.abc import Iterable, Iterator, Mapping
from zlib import compress, decompressobj

from app.domain.context_compaction import UTF8_BYTES_PER_ESTIMATED_TOKEN
from app.domain.itemized.derived_execution import (
    DEFAULT_COMPOSER_PREDICTION_HISTORY,
    BoundedDerivedText,
    ComposerPredictionHistoryPolicy,
    ComposerPredictionSource,
    DerivedTextField,
)
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)

_VISIBLE_TEXT_LIMIT = 64 * 1024
# 零长度 BLOB 的正文可在已有 canonical Item 边界内读取；压缩正文始终非空。
CANONICAL_PROJECTION_BODY = b""
_CANONICAL_BODY_LIMIT = 32 * 1024
_RECENT_TEXT = (("question", 2048), ("summary", 3072), ("previous_reply", 2048))

_READ_VIEW_TEXT = {facet: f"""
WITH selected_set AS MATERIALIZED (
    SELECT sets.set_sequence,sets.directory_id,sets.prefix_end
    FROM context_views view JOIN context_block_sets sets ON sets.set_sequence=view.block_set_sequence
    WHERE view.view_id=:view
), prefix_boundary AS MATERIALIZED (
    SELECT MAX(member.logical_item_ordinal) AS last_ordinal FROM context_membership_items member
    WHERE member.block_id=(
        SELECT block_id FROM context_block_page_entries
        WHERE page_id=(
            SELECT page_id FROM context_block_page_refs
            WHERE directory_id=(SELECT directory_id FROM selected_set) AND page_ordinal<(SELECT prefix_end FROM selected_set)
            ORDER BY page_ordinal DESC LIMIT 1
        )
        ORDER BY block_ordinal DESC LIMIT 1
    )
), directory_candidate AS MATERIALIZED (
    SELECT page_id,{facet}_ordinal FROM context_block_page_refs
    WHERE directory_id=(SELECT directory_id FROM selected_set)
      AND {facet}_ordinal<=MIN(:cutoff,(SELECT last_ordinal FROM prefix_boundary))
    ORDER BY {facet}_ordinal DESC LIMIT 1
), candidate_page AS MATERIALIZED (
    SELECT page_id,{facet}_ordinal FROM directory_candidate
    UNION ALL
    SELECT page_id,{facet}_ordinal FROM context_block_page_refs
    WHERE owner_set=(SELECT set_sequence FROM selected_set) AND {facet}_ordinal<=:cutoff
    ORDER BY {facet}_ordinal DESC LIMIT 1
), candidate_block AS MATERIALIZED (
    SELECT block_id FROM candidate_page
    CROSS JOIN context_block_page_entries entry USING(page_id)
    WHERE entry.{facet}_ordinal<=:cutoff
    ORDER BY entry.{facet}_ordinal DESC LIMIT 1
), selected AS MATERIALIZED (
    SELECT member.item_sequence,member.logical_item_ordinal,candidate.block_id FROM candidate_block candidate
    CROSS JOIN context_text_members member ON member.block_id=candidate.block_id AND member.facet=:facet
    WHERE member.logical_item_ordinal<=:cutoff
    ORDER BY member.logical_item_ordinal DESC LIMIT 1
)
SELECT item.item_id,CASE WHEN :length_only THEN projection.content_length ELSE projection.content END,
       item.turn_id,selected.logical_item_ordinal,membership.source_kind
FROM candidate_block LEFT JOIN selected ON 1
LEFT JOIN item_catalog item USING(item_sequence)
LEFT JOIN item_projections projection ON projection.item_sequence=selected.item_sequence
LEFT JOIN context_membership_items membership
  ON membership.block_id=selected.block_id AND membership.logical_item_ordinal=selected.logical_item_ordinal
""" for facet, _ in _RECENT_TEXT}

# 沿发布回执的物理段查找最近的入选正文。目录范围和截断页各走原索引；
# 页内只检验固定数量的块与成员，不打开未选中的正文。
_READ_FROZEN_TEXT = {facet: f"""
WITH selected_set AS MATERIALIZED (
    SELECT sets.set_sequence,sets.directory_id,sets.prefix_end
    FROM context_views view JOIN context_block_sets sets ON sets.set_sequence=view.block_set_sequence
    WHERE view.view_id=:view
), directory_boundary AS MATERIALIZED (
    SELECT ref.first_context_ordinal FROM selected_set
    CROSS JOIN context_block_page_refs ref ON ref.directory_id=selected_set.directory_id
    WHERE ref.page_ordinal<selected_set.prefix_end
    ORDER BY ref.page_ordinal DESC LIMIT 1
), cutoff_page AS MATERIALIZED (
    SELECT ref.page_id FROM selected_set
    CROSS JOIN context_block_page_refs ref INDEXED BY block_directory_context_cutoff
      ON ref.directory_id=selected_set.directory_id
    WHERE ref.directory_id IS NOT NULL AND ref.page_ordinal<selected_set.prefix_end
      AND ref.first_context_ordinal<=MIN(:context_cutoff,
          COALESCE((SELECT first_context_ordinal FROM directory_boundary), :context_cutoff))
    ORDER BY ref.first_context_ordinal DESC,ref.page_ordinal DESC LIMIT 1
), directory_end AS MATERIALIZED (
    SELECT MAX(member.logical_item_ordinal) AS last_ordinal FROM cutoff_page
    CROSS JOIN context_block_page_entries entry USING(page_id)
    CROSS JOIN context_membership_items member ON member.block_id=entry.block_id
), directory_candidates AS MATERIALIZED (
    SELECT ref.page_id,ref.page_ordinal FROM selected_set
    CROSS JOIN context_block_page_refs ref INDEXED BY block_directory_{facet}_seek
      ON ref.directory_id=selected_set.directory_id
    WHERE ref.directory_id IS NOT NULL AND ref.page_ordinal<selected_set.prefix_end
      AND ref.{facet}_ordinal<=(SELECT last_ordinal FROM directory_end)
    ORDER BY ref.{facet}_ordinal DESC,ref.page_ordinal DESC LIMIT 9
), candidate_pages AS MATERIALIZED (
    SELECT page_id,page_ordinal FROM directory_candidates
    UNION ALL
    SELECT ref.page_id,ref.page_ordinal FROM selected_set
    CROSS JOIN context_block_page_refs ref ON ref.owner_set=selected_set.set_sequence
    WHERE ref.{facet}_ordinal IS NOT NULL AND ref.first_context_ordinal<=:context_cutoff
), selected AS MATERIALIZED (
SELECT item.item_id,projection.content,member.logical_item_ordinal
FROM candidate_pages page
CROSS JOIN context_block_page_entries entry ON entry.page_id=page.page_id
CROSS JOIN context_membership_items member ON member.block_id=entry.block_id
CROSS JOIN context_text_members text ON text.block_id=member.block_id
    AND text.logical_item_ordinal=member.logical_item_ordinal AND text.facet=:facet
CROSS JOIN item_catalog item ON item.item_sequence=member.item_sequence
LEFT JOIN item_projections projection ON projection.item_sequence=member.item_sequence
WHERE entry.{facet}_ordinal IS NOT NULL
  AND member.source_kind='canonical' AND member.context_selected=1
  AND member.context_ordinal<=:context_cutoff AND item.commit_id<=:commit_cutoff
ORDER BY page.page_ordinal DESC,entry.block_ordinal DESC,member.logical_item_ordinal DESC LIMIT 1
)
SELECT selected.item_id,selected.content,selected.logical_item_ordinal,more.overflow
FROM (SELECT COUNT(*)=9 AS overflow FROM directory_candidates) more
LEFT JOIN selected ON 1
""" for facet, _ in _RECENT_TEXT}

# 最新 Turn 由当前选集的末个坐标页确定。final 指针来自原 TurnRecord。
_LATEST_PREDICTION_TURN = """
WITH tail AS MATERIALIZED (
    SELECT page.page_id
    FROM context_views view
    CROSS JOIN context_turn_set_pages page ON page.set_sequence=view.turn_set_sequence
    WHERE view.view_id=:view
    ORDER BY page.page_ordinal DESC LIMIT 1
), latest AS MATERIALIZED (
    SELECT coordinate.turn_ordinal
    FROM tail CROSS JOIN context_turn_page_coordinates coordinate USING(page_id)
    ORDER BY coordinate.logical_turn_ordinal DESC LIMIT 1
)
SELECT turn.root_input_item_id,turn.final_item_id
FROM latest
CROSS JOIN turn_records turn USING(turn_ordinal)
CROSS JOIN executions execution ON execution.execution_id=turn.last_execution_id
WHERE turn.turn_id=:turn AND turn.session_id=:session AND turn.thread_id=:thread
  AND turn.status='completed' AND execution.job_id=:job
  AND execution.session_id=turn.session_id AND execution.thread_id=turn.thread_id
  AND execution.turn_id=turn.turn_id
"""

_PREDICTION_ITEM = f"""
SELECT item.item_id,projection.content,item.semantic_kind,item.turn_scope,member.logical_item_ordinal
FROM context_views view
CROSS JOIN item_catalog item ON item.item_id=:item
CROSS JOIN context_membership_items member USING(item_sequence)
CROSS JOIN context_block_page_entries entry USING(block_id)
LEFT JOIN item_projections projection ON projection.item_sequence=item.item_sequence
WHERE view.view_id=:view AND item.turn_id=:turn AND item.status='completed'
  AND member.visible=1 AND member.source_kind='canonical'
  AND {page_in_set_sql('entry', 'view.block_set_sequence')}
LIMIT 1
"""


def pack_projection_text(text: str) -> str | bytes:
    """短文本直接存 UTF-8；较长预览按单条记录压缩。"""
    raw = text.encode("utf-8")
    if len(raw) < 128:
        return text
    packed = compress(raw, level=1)
    return packed if len(packed) < len(raw) else text


def unpack_projection_text(value: str | bytes, *, prefix_bytes: int | None = None) -> str:
    if isinstance(value, bytes):
        decoder = decompressobj()
        limit = prefix_bytes if prefix_bytes is not None else _VISIBLE_TEXT_LIMIT * 4
        raw = decoder.decompress(value, limit)
        if not decoder.eof and (prefix_bytes is None or len(raw) != prefix_bytes):
            raise RuntimeError("item_projections 压缩文本不完整或超过单条预览上限")
        return utf_8_decode(raw, "strict", decoder.eof)[0]
    text = strict_text(value, field="item_projections.content", allow_empty=True)
    if prefix_bytes is None:
        return text
    return utf_8_decode(text[:prefix_bytes].encode("utf-8")[:prefix_bytes], "strict", False)[0]


def download_confirmation_preview(text: str) -> str:
    """历史轮廓只内联待用户确认的下载回执；其余工具正文按需读 canonical。"""
    if not text.lstrip().startswith("{"):
        return ""
    try:
        receipt = json.loads(text)
        if isinstance(receipt, dict) and receipt.get("status") == "success":
            receipt = receipt["result"]
    except (json.JSONDecodeError, RecursionError):
        return ""
    return text if isinstance(receipt, dict) and receipt.get("state") == "awaiting_user_confirmation" else ""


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
        value = payload.get("content") if isinstance(payload, Mapping) else payload
        yield from _preview_text_parts(value)
    elif item.semantic_kind == SemanticKind.COMPACTION_SUMMARY:
        yield item.summary_text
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
    (
        item_sequence,
        item_id,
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
        phase,
        created_at,
        updated_at,
    ) = row
    item_sequence = strict_non_negative_int(
        item_sequence, field="item_projections.item_sequence"
    )
    if item_sequence == 0:
        raise RuntimeError("item_projections.item_sequence 必须大于 0")
    item_id = strict_text(item_id, field="item_projections.item_id")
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
    content = unpack_projection_text(content)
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
    phase = strict_optional_text(phase, field=f"item_projections.phase:{item_id}")
    created_at = strict_text(created_at, field=f"item_projections.created_at:{item_id}")
    updated_at = strict_text(updated_at, field=f"item_projections.updated_at:{item_id}")
    return {
        "item_sequence": item_sequence,
        "item_id": item_id,
        "id": item_id,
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
        "has_reasoning": int(semantic_kind == SemanticKind.REASONING),
        "has_tool_calls": int(semantic_kind == SemanticKind.TOOL_CALL),
        "phase": phase,
        "projection_version": 1,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def item_preview_text(item: CanonicalItemRecord) -> tuple[str, int, int, int, str | None]:
    """从已验证的正文生成唯一有界展示投影，读取、首次写入和局部重建共用。"""
    # 摘要只保留前缀；逐段累计原始字符数，避免先拼接完整长正文再丢弃。
    parts: list[str] = []
    content_length = 0
    if item.semantic_kind != SemanticKind.REASONING:
        for text in _projection_text_parts(item):
            if content_length < _VISIBLE_TEXT_LIMIT:
                parts.append(text[:_VISIBLE_TEXT_LIMIT - content_length])
            content_length += len(text)
    content = "".join(parts)
    if item.semantic_kind == SemanticKind.TOOL_RESULT:
        content = download_confirmation_preview(content) if content_length <= _VISIBLE_TEXT_LIMIT else ""
        content_length = len(content)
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
    if item.has_read_file_image:
        phase = "tool_result_image"
    return content, content_length, int(content_length > _VISIBLE_TEXT_LIMIT), int(content.startswith("[拒绝]")), phase


ItemPreview = tuple[str | bytes, int, int, int, str | None]


def item_preview(item: CanonicalItemRecord, jsonl_length: int, *, final_answer: bool = False) -> ItemPreview:
    content, length, truncated, refusal, phase = item_preview_text(item)
    packed = pack_projection_text(content)
    if (item.semantic_kind in {SemanticKind.USER_INPUT, SemanticKind.ASSISTANT_OUTPUT, SemanticKind.COMPACTION_SUMMARY}
            and item.resolved_summary is None
            and jsonl_length <= _CANONICAL_BODY_LIMIT and len(packed) >= 128):
        packed = CANONICAL_PROJECTION_BODY
    return packed, length, truncated, refusal, "final_answer" if final_answer else phase


class RolloutProjectionMixin:
    """只写入派生 projection，不创建第二份 canonical payload 事实源。"""

    def _view_text_cut(self, connection: sqlite3.Connection) -> tuple[str, int | None] | None:
        view_id = self._active_context_view_id(connection, "")
        if view_id is None:
            return None
        row = connection.execute(
            "SELECT member.logical_item_ordinal FROM context_views view "
            "CROSS JOIN context_block_page_refs tail ON tail.owner_set=view.block_set_sequence "
            "CROSS JOIN context_membership_items member ON member.block_id=(SELECT block_id "
            "FROM context_block_page_entries WHERE page_id=tail.page_id ORDER BY block_ordinal DESC LIMIT 1) "
            "WHERE view.view_id=? "
            "ORDER BY member.logical_item_ordinal DESC LIMIT 1", (view_id,),
        ).fetchone()
        return view_id, None if row is None else row[0]

    def published_fork_text_cut(self, session_id: str, thread_id: str) -> tuple[str, int | None] | None:
        """首次发布 owner 尚持准入 gate 时，绑定已物化目标的实际成员尾端。"""
        try:
            with self.read_connection(session_id, thread_id) as connection:
                cut = self._view_text_cut(connection)
                if cut is None:
                    raise RuntimeError("已物化 Fork 缺少目标视图")
                return cut
        except RolloutNotMaterializedError:
            if self.fork_history_segments(session_id, thread_id):
                return None
            raise

    def read_shared_fork_title_text(
        self, session_id: str, thread_id: str, *, recent_context: bool,
    ) -> BoundedDerivedText | None:
        """未物化子 Thread 只消费发布的不可变共享段。"""
        facets = dict(_RECENT_TEXT if recent_context else _RECENT_TEXT[:1])
        remaining = set(facets)
        fields: dict[str, DerivedTextField] = {}
        cut = None
        for segment in reversed(self.fork_history_segments(session_id, thread_id)):
            with self.open_frozen_fork_snapshot(session_id, segment) as (source, _):
                for facet in tuple(remaining):
                    row = source.connection.execute(_READ_FROZEN_TEXT[facet], {
                        "view": segment.view_id, "facet": facet,
                        "context_cutoff": segment.context_cutoff, "commit_cutoff": segment.commit_cutoff,
                    }).fetchone()
                    item_id, packed, ordinal, overflow = row
                    if item_id is None:
                        if overflow:
                            raise RuntimeError(f"Fork 命名的冻结候选超出读取上限: {segment.view_id}/{facet}")
                        continue
                    if packed is None:
                        raise RuntimeError(f"Fork 命名缺少已选 Item 的文本投影: {segment.view_id}/{item_id}")
                    text = self.read_projection_texts(
                        source.session_id, source.thread_id, ((item_id, packed),), snapshot=source,
                    )[item_id].encode("utf-8")[:facets[facet]].decode("utf-8", errors="ignore").strip()
                    remaining.remove(facet)
                    if text:
                        fields[facet] = DerivedTextField(name=facet, item_id=item_id, text=text)
                        if facet == "question":
                            cut = segment.view_id, ordinal
            if not remaining:
                break
        if cut is None:
            return None
        return BoundedDerivedText(view_id=cut[0], last_included_ordinal=cut[1],
                                  fields=tuple(fields[facet] for facet in facets if facet in fields))

    def read_bounded_view_text(
        self, session_id: str, thread_id: str, *,
        recent_context: bool, cut: tuple[str, int | None] | None = None,
        required_question_id: str | None = None,
    ) -> BoundedDerivedText | None:
        """在一次读事务中索引定位。指定 cut 时绝不改读 view 的实时尾部。"""
        try:
            with self.open_read_snapshot(session_id, thread_id) as snapshot:
                connection = snapshot.connection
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
                        _READ_VIEW_TEXT[facet], {"view": view_id, "facet": facet, "cutoff": upper, "length_only": False},
                    ).fetchone()
                    if row is not None and (row[0] is None or row[1] is None):
                        raise RuntimeError(f"命名视图的文本定位缺少投影: {view_id}/{facet}/{upper}")
                    text = ""
                    if row is not None:
                        item_id, packed = row[:2]
                        text = self.read_projection_texts(
                            session_id, thread_id, ((item_id, packed),), snapshot=snapshot,
                        )[item_id].encode("utf-8")[:limit].decode("utf-8", errors="ignore").strip()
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

    def read_composer_prediction_source(
        self, session_id: str, thread_id: str, *, turn_id: str, job_id: str,
        policy: ComposerPredictionHistoryPolicy = DEFAULT_COMPOSER_PREDICTION_HISTORY,
    ) -> ComposerPredictionSource | None:
        """在同一只读快照内按已提交选集和精确终态有界取材。"""
        try:
            with self.open_read_snapshot(session_id, thread_id) as snapshot:
                cut = self._view_text_cut(snapshot.connection)
                if cut is None or cut[1] is None:
                    return None
                view_id, upper = cut
                return self._read_composer_prediction_fields(
                    session_id, thread_id, turn_id, job_id, view_id, upper, snapshot, policy,
                )
        except RolloutNotMaterializedError:
            return None

    def idle_compaction_prefix_view(self, session_id: str, thread_id: str) -> str | None:
        """最多检查八条可见用户正文长度；这里只判断是否值得继续定位冻结闭合范围。"""
        try:
            with self.open_read_snapshot(session_id, thread_id) as snapshot:
                cut = self._view_text_cut(snapshot.connection)
                if cut is None or cut[1] is None:
                    return None
                view_id, upper = cut
                text_chars = 0
                for index in range(9):
                    row = snapshot.connection.execute(_READ_VIEW_TEXT["question"], {
                        "view": view_id, "facet": "question", "cutoff": upper, "length_only": True,
                    }).fetchone()
                    if row is None or row[3] is None:
                        return None
                    upper = row[3] - 1
                    # 最新用户输入及后面的记录不在原预备范围内。
                    if index and row[4] == "canonical":
                        text_chars += row[1] or 0
                        if text_chars >= 64_000:
                            return view_id
                    if upper < 1:
                        return None
        except RolloutNotMaterializedError:
            return None
        return None

    def _read_composer_prediction_fields(
        self, session_id: str, thread_id: str, turn_id: str, job_id: str,
        view_id: str, upper: int, snapshot: RolloutReadSnapshot, policy: ComposerPredictionHistoryPolicy,
    ) -> ComposerPredictionSource | None:
        connection = snapshot.connection
        identity = {"view": view_id, "turn": turn_id, "job": job_id, "session": session_id, "thread": thread_id}
        turn = connection.execute(_LATEST_PREDICTION_TURN, identity).fetchone()
        if turn is None:
            return None
        root = connection.execute(_PREDICTION_ITEM, {**identity, "item": turn[0]}).fetchone()
        if root is None or root[2:4] != ("user_input", "turn_root"):
            return None
        final = connection.execute(_PREDICTION_ITEM, {**identity, "item": turn[1]}).fetchone()
        if final is None or final[2] != "assistant_output" or not root[4] < final[4] <= upper:
            raise RuntimeError(f"预测来源与当前 Turn 的最终回复不一致: {turn_id}/{turn[1]}")
        question = connection.execute(_READ_VIEW_TEXT["question"], {
            "view": view_id, "facet": "question", "cutoff": upper, "length_only": False,
        }).fetchone()
        if question is None or question[2] != turn_id or question[4] != "canonical":
            return None
        if not root[4] <= question[3] <= upper:
            raise RuntimeError(f"预测来源的当前需求超出 Turn 范围: {turn_id}/{question[0]}")
        # [] 及作为 content 的外引号占四字节，其余按追加的 JSON 行计算。
        remaining = policy.history_tokens * UTF8_BYTES_PER_ESTIMATED_TOKEN - policy.wire_bytes("[]")
        scope = (session_id, thread_id)

        def read_field(name: str, row: tuple, *, raw_limit: int | None = None,
                       reserve: int = 0) -> DerivedTextField | None:
            nonlocal remaining
            available = remaining - reserve
            if available <= policy.wire_bytes(policy.encode([name, ""])):
                return None
            item_id, packed = row[:2]
            if item_id is None or packed is None:
                raise RuntimeError(f"预测来源缺少 Item 文本投影: {view_id}/{name}/{turn_id}")
            text = self.read_projection_texts(
                *scope, ((item_id, packed),), snapshot=snapshot, prefix_bytes=min(available, raw_limit or available),
            )[item_id]

            def cost(prefix: str) -> int:
                return policy.wire_bytes(policy.encode([name, prefix])) - 1  # 替换外引号为行分隔

            if cost(text) > available:
                low, high = 0, len(text)
                while low < high:
                    mid = (low + high + 1) // 2
                    if cost(text[:mid]) <= available:
                        low = mid
                    else:
                        high = mid - 1
                text = text[:low]
            if not text.strip():
                return None
            remaining -= cost(text)
            return DerivedTextField(name=name, item_id=item_id, text=text)

        user_bytes = policy.user_tokens * UTF8_BYTES_PER_ESTIMATED_TOKEN
        final_reserve = policy.wire_bytes(policy.encode(["final_reply", "字"])) + 4
        latest = read_field("question", question, raw_limit=user_bytes, reserve=final_reserve)
        reply = read_field("final_reply", final)
        if latest is None or reply is None:
            return None

        # 已采用摘要的逻辑位置可以在用户根消息之后；投影保存摘要正文。
        summary = connection.execute(_READ_VIEW_TEXT["summary"], {
            "view": view_id, "facet": "summary", "cutoff": final[4] - 1, "length_only": False,
        }).fetchone()
        adopted = read_field("applied_summary", summary) if summary is not None else None
        prior_fields = []
        cutoff = question[3] - 1
        for _ in range(policy.user_messages - 1):
            if cutoff < 1 or remaining <= policy.wire_bytes(policy.encode(["previous_intent", ""])):
                break
            prior = connection.execute(_READ_VIEW_TEXT["question"], {
                "view": view_id, "facet": "question", "cutoff": cutoff, "length_only": False,
            }).fetchone()
            if prior is None or prior[3] is None or prior[4] != "canonical":
                break
            cutoff = prior[3] - 1
            field = read_field("previous_intent", prior, raw_limit=user_bytes)
            if field is not None:
                prior_fields.append(field)
        fields = (*((adopted,) if adopted is not None else ()), *reversed(prior_fields), latest, reply)
        return ComposerPredictionSource(view_id=view_id, last_included_ordinal=upper, fields=fields)

    def _insert_item_projection(
        self,
        connection: sqlite3.Connection,
        item: CanonicalItemRecord,
        updated_at: str,
        preview: ItemPreview,
    ) -> None:
        """写入同一快照核定的展示投影和更新时间。"""
        result = connection.execute(
            "INSERT INTO item_projections(item_sequence, content, content_length, content_truncated, is_refusal, "
            "phase, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item.item_sequence, *preview, updated_at),
        )
        if result.rowcount != 1:
            raise RuntimeError(f"item projection 写入影响行数异常: {item.item_id}")


    def read_projection_texts(
        self,
        session_id: str,
        thread_id: str,
        bodies: Iterable[tuple[str, str | bytes]],
        *,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
        prefix_bytes: int | None = None,
    ) -> dict[str, str]:
        """只补读已选定的短 canonical Item，可按字节上限解码正文前缀。"""
        packed = dict(bodies)
        ids = tuple(item_id for item_id, body in packed.items() if body == CANONICAL_PROJECTION_BODY)
        if ids:
            for item in self.read_items(
                session_id, thread_id, item_ids=ids, checkpoint_ns=checkpoint_ns, snapshot=snapshot,
                connection=connection, max_item_bytes=_CANONICAL_BODY_LIMIT,
            ):
                packed[item.item_id] = canonical_projection_content(item)
        return {item_id: unpack_projection_text(body, prefix_bytes=prefix_bytes) for item_id, body in packed.items()}

    def read_item_projections(
        self,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str = "",
        item_ids: Iterable[str] | None = None,
    ) -> list[dict[str, object]]:
        """先读取 Item 投影，再按请求的 Item 身份补读未重复存储的正文。"""
        values = tuple(dict.fromkeys(item_ids or ()))
        try:
            with self.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
                query = (
                    "SELECT ic.item_sequence, ic.item_id, ic.semantic_kind, ic.payload_kind, ic.status, "
                    "ic.turn_id, ic.turn_scope, ic.message_group_id, ic.wire_role, ip.content, "
                    "ip.content_length, ip.content_truncated, ip.phase, ic.created_at, ip.updated_at "
                    "FROM item_catalog AS ic CROSS JOIN item_projections AS ip ON ip.item_sequence=ic.item_sequence "
                )
                if values:
                    query += f"WHERE ic.item_id IN ({','.join('?' for _ in values)}) "
                rows = snapshot.connection.execute(query + "ORDER BY ic.item_sequence", values).fetchall()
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
                texts = self.read_projection_texts(
                    session_id, thread_id, ((row[1], row[9]) for row in rows), checkpoint_ns=checkpoint_ns,
                    snapshot=snapshot,
                )
        except RolloutNotMaterializedError:
            if values:
                raise KeyError(
                    "item projection 缺少请求的 canonical item: " + ",".join(values)
                ) from None
            return []
        return [_decode_item_projection_row((*row[:9], texts[row[1]], *row[10:])) for row in rows]
