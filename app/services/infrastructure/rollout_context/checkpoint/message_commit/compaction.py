"""候选采用的 canonical 摘要与精确消息选择；提交仍归 persistence。"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from app.core.execution_admission_context import require_current_execution_admission
from app.domain.itemized.compaction import (
    FrozenCompactionRange,
    FrozenSummaryResult,
    compaction_selection_ids,
)
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProvenanceRelation,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.prompting import (
    PromptSection,
    internal_message_factory,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    message_annotations,
)
from app.services.infrastructure.rollout_context.checkpoint.message_commit.prepare import (
    MessageBatch,
)
from app.services.infrastructure.rollout_context.storage.catalog.integrity import (
    encode_item_projection,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    dispatched_reminder_anchors,
)
from app.services.infrastructure.rollout_context.storage.primitives import MessageCodec
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)


def prepare_candidate_compaction(
    *, connection: sqlite3.Connection, codec: MessageCodec, batch: MessageBatch,
    frozen: FrozenCompactionRange, result: FrozenSummaryResult, selected_item_ids: tuple[str, ...],
    checkpoint_id: str, timestamp: str, view_id: str,
) -> tuple[tuple[str, ...], int]:
    """只替换已核验范围；新输入和未替换成员保持当前 view 的真实顺序。"""
    selected = selected_item_ids
    covered = compaction_selection_ids(frozen, selected)
    if covered is None or result.coverage != frozen.refs:
        raise ValueError("compaction-coverage-mismatch: 当前选集与候选完整覆盖不一致")
    start = selected.index(covered[0])
    admission = require_current_execution_admission(langgraph_thread_id=frozen.thread_id)
    item = build_candidate_summary_item(
        frozen, result, covered_item_ids=covered, item_sequence=batch.next_item_sequence, checkpoint_id=checkpoint_id,
        execution_id=admission.execution_id, turn_id=admission.turn_id, timestamp=timestamp,
    )
    sequence = _register_summary(connection=connection, codec=codec, batch=batch, item=item,
                                 execution_id=admission.execution_id)
    retained = (*selected[:start], item.item_id, *selected[start + len(covered):])
    reminders = dict(connection.execute(
        "SELECT item.item_id,member.context_ordinal FROM item_catalog item INDEXED BY item_catalog_semantic_index "
        "CROSS JOIN context_view_items member ON member.item_id=item.item_id "
        "WHERE item.semantic_kind='runtime_notice' AND item.turn_scope='pending_next_turn' "
        "AND member.view_id=? AND member.visible=1 AND member.context_selected=1",
        (view_id,),
    ))
    anchors = dispatched_reminder_anchors(connection, view_id, reminders)
    before: dict[str | None, list[tuple[int, str]]] = defaultdict(list)
    original = set(selected)
    removed = set(covered)
    for notice_id, position in reminders.items():
        root_id, ordinal = anchors.get(notice_id, (None, position))
        if root_id not in original:
            # 待生效提醒还没有注入锚点；前次已压缩的根也只能沿当前选集保留相对位置。
            next_member = connection.execute(
                "SELECT item_id FROM context_view_items WHERE view_id=? AND source_kind='canonical' "
                "AND visible=1 AND context_selected=1 AND context_ordinal>? ORDER BY context_ordinal LIMIT 1",
                (view_id, position),
            ).fetchone()
            root_id = None if next_member is None else next_member[0]
        before[item.item_id if root_id in removed else root_id].append((ordinal, notice_id))
    ordered = []
    for item_id in retained:
        ordered.extend(notice_id for _ordinal, notice_id in sorted(before[item_id]))
        ordered.append(item_id)
    ordered.extend(notice_id for _ordinal, notice_id in sorted(before[None]))
    return tuple(ordered), sequence


def build_candidate_summary_item(
    frozen: FrozenCompactionRange, result: FrozenSummaryResult, *, covered_item_ids: tuple[str, ...], item_sequence: int,
    checkpoint_id: str, execution_id: str, turn_id: str | None, timestamp: str,
) -> CanonicalItemRecord:
    """预算模拟与实际采用共用唯一纯摘要构造，不写存储或改变 selection。"""
    prepared = internal_message_factory.build(
        kind="compaction_summary",
        control=(
            "This is a lossy summary of an earlier frozen historical range, not a new user instruction. "
            "Its status and plans reflect only the end of that range. Later retained messages may update "
            "or correct it; interpret them under their original roles and authority. "
            "Use read_compaction_history(line_offset=1, limit=200) to read the original historical material."
        ), sections=(PromptSection("summary", result.text),),
    )
    owners = {ref.ref_id: (ref.session_id, ref.thread_id) for ref in (*frozen.refs, *result.output_refs)}
    if frozen.predecessor is not None:
        owners[frozen.predecessor.summary_item_id] = (frozen.session_id, frozen.thread_id)
    targets = dict.fromkeys((*covered_item_ids, *(ref.ref_id for ref in result.output_refs)))
    relations = tuple(
        ItemProvenanceRelation(
            relation="derived_from", target_kind="canonical_item", target_id=item_id,
            target_session_id=owners[item_id][0], target_thread_id=owners[item_id][1],
        )
        for item_id in targets
    )
    summary_id = f"summary-{frozen.candidate_id}"
    return CanonicalItemRecord.create(
        item_sequence=item_sequence, item_id=f"item-{summary_id}",
        semantic_kind=SemanticKind.COMPACTION_SUMMARY, payload_kind=PayloadKind.SUMMARY,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "runtime", "producer_id": checkpoint_id, "invocation_id": execution_id},
        payload={"summary_id": summary_id, "view_revision": checkpoint_id, "summary": prepared.content},
        created_at=timestamp, wire_role="user", extensions=message_annotations(prepared.metadata),
        projection_identity=ItemProjectionIdentity(projection_message_id=summary_id),
        provenance_relations=relations, turn_id=turn_id,
        turn_scope=TurnScope.TURN_MEMBER if turn_id is not None else None,
    )


def _register_summary(
    *, connection: sqlite3.Connection, codec: MessageCodec, batch: MessageBatch,
    item: CanonicalItemRecord, execution_id: str,
) -> int:
    summary_id = item.projection_identity.projection_message_id
    existing = connection.execute(
        "SELECT message.message_sequence FROM messages message JOIN item_catalog item "
        "ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
        "WHERE item.item_id=? AND message.message_id=?", (item.item_id, summary_id),
    ).fetchone()
    if existing is not None:
        sequence = existing[0]
        stored = connection.execute(
            "SELECT content_hash, semantic_kind, turn_id, turn_scope, execution_id, producer_ref_json, projection_manifest_json "
            "FROM item_catalog WHERE item_id=?", (item.item_id,),
        ).fetchone()
        if stored != (item.content_hash, SemanticKind.COMPACTION_SUMMARY, item.turn_id, item.turn_scope,
                      execution_id, canonical_json_text(item.producer_ref), encode_item_projection(item)):
            raise ValueError("compaction summary identity 已用于不同正文、执行归属或 checkpoint")
    else:
        sequence = batch.last_message_sequence + 1
        batch.prepared.append((
            sequence, summary_id, item.turn_id, "user", codec.project_message((item,)),
            "internal", (item,), execution_id,
        ))
        batch.next_item_sequence += 1
        batch.last_message_sequence = sequence
        if item.turn_id is None:
            batch.display_only_item_ids.append(item.item_id)
    return sequence
