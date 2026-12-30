"""只读取一个已提交的 Thread 历史快照，并为任务交付有界的原文。"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from time import monotonic
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.execution_identity import get_current_gateway_id
from app.core.resource_uri import thread_resource_uri
from app.domain.itemized.derived_execution import BoundedDerivedText, DerivedTextField
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidenceItem,
    HistoryEvidencePage,
    HistoryEvidenceRequest,
)
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_time import (
    history_compaction_scope,
    history_time_bounds,
    history_time_candidates,
    history_time_read_budget,
    history_view_retained,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    canonical_projection_content,
)
from app.services.infrastructure.rollout_history.errors import (
    InvalidTurnCursorError,
    StaleTurnCursorError,
)
from app.services.infrastructure.rollout_history.snapshot import IndexedHistory

_MAX_CANDIDATES = 256
_MAX_BYTES = 256 * 1024
_TIME_BUDGET_SECONDS = 1.0
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_EARLIEST = -(2 ** 63)
_LATEST = 2 ** 63 - 1


class _EvidenceBoundary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    workspace_id: str
    session_id: str
    thread_id: str
    rollout_id: str | None
    view_id: str | None
    epoch: int = Field(ge=1)
    item_upper: int = Field(ge=0)
    commit_upper: int = Field(ge=0)
    visible_upper: int = Field(ge=-1)
    start: int
    end: int
    include_tool_results: bool
    after: tuple[int, int] | None = None

    def token(self) -> str:
        return base64.urlsafe_b64encode(self.model_dump_json().encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, token: str) -> _EvidenceBoundary:
        try:
            return cls.model_validate_json(base64.b64decode(
                token + "=" * (-len(token) % 4), altchars=b"-_", validate=True,
            ))
        except ValueError as error:
            raise InvalidTurnCursorError("历史取材续点格式无效") from error


def _utc_us(value: datetime) -> int:
    span = value.astimezone(UTC) - _EPOCH
    return (span.days * 86400 + span.seconds) * 1_000_000 + span.microseconds


def _input_id(items: tuple[HistoryEvidenceItem, ...], *, include_tool_results: bool) -> str:
    return sha256_jcs({"projection": "conversation-text:v1", "include_tool_results": include_tool_results, "items": [
        (item.item_id, item.version) for item in items
    ]})


def bounded_evidence_text(page: HistoryEvidencePage) -> BoundedDerivedText | None:
    """为原有单次有界派生准备最多三段正文，保留原 view 坐标。"""
    if not page.items or page.boundary is None:
        return None
    boundary = _EvidenceBoundary.decode(page.boundary)
    if boundary.view_id is None:
        raise InvalidTurnCursorError("空历史范围不能携带取材正文")
    return BoundedDerivedText(
        view_id=boundary.view_id, last_included_ordinal=boundary.visible_upper,
        fields=tuple(
            DerivedTextField(name=f"{item.role}_{index}", item_id=item.item_id,
                             text=item.text.encode()[:2048].decode(errors="ignore"))
            for index, item in enumerate(page.items, 1)
        ),
    )


def _require_retained_boundary(indexed: IndexedHistory, boundary: _EvidenceBoundary) -> None:
    snapshot = indexed.snapshot
    if boundary.rollout_id != indexed.rollout_id:
        raise InvalidTurnCursorError("历史取材续点与 Rollout 不符")
    if boundary.view_id is None or indexed.view_id is None or boundary.epoch != indexed.projection_epoch or not history_view_retained(
        snapshot.connection, view_id=boundary.view_id, active_view_id=indexed.view_id,
        branch_id=snapshot.manifest.active_branch_id,
    ):
        raise StaleTurnCursorError(
            session_id=snapshot.session_id, cursor_epoch=boundary.epoch, current_epoch=indexed.projection_epoch,
        )


def _require_evidence_owner(
    boundary: _EvidenceBoundary, workspace_id: str, session_id: str, thread_id: str,
) -> None:
    if (boundary.workspace_id, boundary.session_id, boundary.thread_id) != (workspace_id, session_id, thread_id):
        raise InvalidTurnCursorError("历史取材续点与来源不符")
    if boundary.view_id is None and (
        boundary.rollout_id is not None or boundary.after is not None
        or (boundary.item_upper, boundary.commit_upper, boundary.visible_upper) != (0, 0, -1)
        or boundary.start >= boundary.end
    ):
        raise InvalidTurnCursorError("空历史取材边界无效")


def check_evidence_boundary(
    indexed: IndexedHistory | None, token: str, *, workspace_id: str, session_id: str, thread_id: str,
) -> None:
    """续页和结果接受共享 view/epoch 核验，无需读取已交付正文。"""
    boundary = _EvidenceBoundary.decode(token)
    _require_evidence_owner(boundary, workspace_id, session_id, thread_id)
    if boundary.view_id is None:
        return
    if indexed is None or boundary.after is not None:
        raise InvalidTurnCursorError("需要原历史取材边界，不能使用续页位置或不可读来源")
    with history_time_read_budget(indexed.snapshot.connection, monotonic() + _TIME_BUDGET_SECONDS):
        _require_retained_boundary(indexed, boundary)


def missing_evidence(
    indexed: IndexedHistory | None, refs: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """精确复核已登记证据，无需加载原文或遍历被截断的后缀。"""
    if indexed is None or indexed.view_id is None:
        return refs
    connection = indexed.snapshot.connection
    with history_time_read_budget(connection, monotonic() + _TIME_BUDGET_SECONDS):
        rows = connection.execute(
            """
            SELECT json_extract(proof.value,'$[0]'), json_extract(proof.value,'$[1]')
            FROM json_each(:refs) proof
            WHERE NOT EXISTS (
                SELECT 1 FROM item_catalog item
                WHERE item.item_id=json_extract(proof.value,'$[0]')
                  AND CAST(item.item_sequence AS TEXT)=json_extract(proof.value,'$[1]')
                  AND (EXISTS (
                    SELECT 1 FROM context_membership_items member INDEXED BY membership_items_identity
                    CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id
                    WHERE member.item_sequence=item.item_sequence AND refs.view_id=:view AND member.visible=1
                  ) OR (EXISTS (SELECT 1 FROM fork_origins) AND EXISTS (
                    SELECT 1 FROM compaction_history_range_index history
                    CROSS JOIN item_catalog summary INDEXED BY item_catalog_semantic_index
                    CROSS JOIN canonical_item_relation_targets relation ON relation.item_sequence=summary.item_sequence
                    CROSS JOIN context_membership_items member INDEXED BY membership_items_identity
                    CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id
                    WHERE history.item_sequence=item.item_sequence AND history.checkpoint_ns=:namespace
                      AND summary.semantic_kind='compaction_summary' AND relation.relation='derived_from'
                      AND relation.target_kind='canonical_item' AND relation.target_id=item.item_id
                      AND relation.target_session_id=history.source_session_id
                      AND relation.target_thread_id=history.source_thread_id
                      AND member.item_sequence=summary.item_sequence AND refs.view_id=:view AND member.visible=1
                  )))
            )
            """,
            {"refs": json.dumps(refs), "view": indexed.view_id, "namespace": indexed.snapshot.checkpoint_ns},
        ).fetchall()
    return tuple((item_id, version) for item_id, version in rows)


def read_evidence(
    reader: RolloutContextReader, indexed: IndexedHistory | None, request: HistoryEvidenceRequest,
    *, session_id: str, thread_id: str,
) -> HistoryEvidencePage:
    deadline = monotonic() + _TIME_BUDGET_SECONDS
    recent = request.mode == "recent"
    start, end = _EARLIEST, _LATEST
    if request.start is not None and request.end is not None:
        start, end = _utc_us(request.start), _utc_us(request.end)
    boundary = _EvidenceBoundary.decode(request.cursor) if request.cursor is not None else None
    if boundary is not None:
        _require_evidence_owner(boundary, reader.workspace_id, session_id, thread_id)
        if (
            (boundary.start, boundary.end) != (start, end)
            or boundary.include_tool_results != request.include_tool_results
            or recent and boundary.after is not None
            or boundary.after is not None and not (start <= boundary.after[0] < end and boundary.after[1] > 0)
        ):
            raise InvalidTurnCursorError("历史取材续点与时间范围或投影策略不符")

    if (boundary is not None and boundary.view_id is None) or indexed is None or indexed.view_id is None:
        if boundary is not None and boundary.view_id is not None:
            raise InvalidTurnCursorError("冻结历史已不可读")
        # 完整任务也冻结尚未执行的 Thread。之后第一次追加不进入这次范围。
        if boundary is None and not recent:
            boundary = _EvidenceBoundary(
                workspace_id=reader.workspace_id, session_id=session_id, thread_id=thread_id,
                rollout_id=None, view_id=None,
                epoch=1, item_upper=0, commit_upper=0, visible_upper=-1, start=start, end=end,
                include_tool_results=request.include_tool_results,
            )
        return HistoryEvidencePage(
            input_id=_input_id((), include_tool_results=request.include_tool_results), complete=True,
            boundary=boundary.token() if boundary is not None else None,
        )

    snapshot = indexed.snapshot
    connection = snapshot.connection
    view_id = indexed.view_id
    if boundary is None:
        item_upper, commit_upper, visible_upper = history_time_bounds(connection, indexed.view_id)
        boundary = _EvidenceBoundary(
            workspace_id=reader.workspace_id, session_id=session_id, thread_id=thread_id, rollout_id=indexed.rollout_id,
            view_id=view_id, epoch=indexed.projection_epoch, item_upper=item_upper, commit_upper=commit_upper,
            visible_upper=visible_upper, start=start, end=end, include_tool_results=request.include_tool_results,
        )
    else:
        assert boundary.view_id is not None
        view_id = boundary.view_id
    with history_time_read_budget(connection, deadline, tool_ids=True) as check:
        if request.cursor is not None:
            _require_retained_boundary(indexed, boundary)
        check()
        summaries, gaps, limited = history_compaction_scope(
            connection, view_id=view_id, item_upper=boundary.item_upper, visible_upper=boundary.visible_upper,
            checkpoint_ns=snapshot.checkpoint_ns, limit=_MAX_CANDIDATES,
        )
        check()
        rows = history_time_candidates(
            connection, view_id=view_id, item_upper=boundary.item_upper, commit_upper=boundary.commit_upper,
            visible_upper=boundary.visible_upper,
            start=start, end=end, position=boundary.after or (end if recent else start, 0),
            reverse=recent, limit=_MAX_CANDIDATES + 1, include_tool_results=request.include_tool_results,
            checkpoint_ns=snapshot.checkpoint_ns, summary_ids=summaries,
        )
    size = 0
    selected: list[str] = []
    oversized: list[str] = []
    last = boundary.after
    consumed = 0
    for timestamp, sequence, item_id, length, visible in rows[:_MAX_CANDIDATES]:
        if visible:
            if length > _MAX_BYTES:
                oversized.append(item_id)
            elif size + length > _MAX_BYTES or len(selected) >= request.limit:
                break
            else:
                selected.append(item_id)
                size += length
        last = timestamp, sequence
        consumed += 1
    by_id = {item.item_id: item for item in reader.read_canonical_items(snapshot, item_ids=selected)} if selected else {}
    if monotonic() >= deadline:
        raise TimeoutError("历史取材达到正文读取期限")
    items = []
    for item_id in reversed(selected) if recent else selected:
        item = by_id[item_id]
        projected = canonical_projection_content(item)
        if projected and (item.source_manifest is None or item.source_manifest.protection == "public"):
            items.append(HistoryEvidenceItem(
                item_uri=thread_resource_uri(reader.workspace_id, session_id, thread_id,
                                             gateway_authority=get_current_gateway_id(), item_id=item_id)
                if item.semantic_kind == "tool_result" else None,
                item_id=item_id, version=str(item.item_sequence), created_at=datetime.fromisoformat(item.created_at), text=projected,
                role="user" if item.semantic_kind == "user_input" else "tool" if item.semantic_kind == "tool_result" else "assistant",
            ))
    evidence = tuple(items)
    exhausted = consumed == len(rows)
    return HistoryEvidencePage(
        input_id=_input_id(evidence, include_tool_results=request.include_tool_results),
        items=evidence, oversized_item_ids=tuple(oversized), incomplete_summary_ids=gaps,
        compaction_coverage_limited=limited,
        scanned_candidates=consumed, read_bytes=size,
        boundary=boundary.model_copy(update={"after": None}).token(),
        next_cursor=None if recent or exhausted else boundary.model_copy(update={"after": last}).token(),
        complete=exhausted and not (oversized or gaps or limited),
    )
