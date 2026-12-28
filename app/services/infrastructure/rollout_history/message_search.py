"""canonical 历史消息的有界正文查询及命中校验；不建立第二份正文索引。"""

import base64
import binascii
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.itemized.records import CanonicalItemRecord
from app.domain.session_catalog import SharedForkSegment
from app.schemas.internal_v2.turn_search import (
    MessageSearchScope,
    TurnMessageLocationDTO,
    TurnMessageMatchDTO,
    TurnMessageReferenceDTO,
    TurnMessageSearchRequest,
    TurnMessageSearchResultsDTO,
)
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    canonical_projection_content,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_history.errors import (
    InvalidTurnCursorError,
    StaleTurnCursorError,
    StaleTurnReferenceError,
)
from app.services.infrastructure.rollout_history.snapshot import IndexedHistory
from app.services.infrastructure.rollout_history.tool_result import (
    ToolOutputChangedError,
    read_tool_result_output,
    tool_result_identity,
)
from app.services.infrastructure.tool_output_store import ToolOutputStore

MAX_SEARCH_ITEMS = 256
MAX_SEARCH_BYTES = 8 * 1024 * 1024
SEARCH_SECONDS = 1.0
PREVIEW_CODEPOINTS = 240


@dataclass
class MessageSearchBudget:
    """多个 Thread 共用一次正文读取预算；单 Thread 入口使用相同上限。"""

    deadline: float
    scanned_items: int = 0
    scanned_bytes: int = 0

    @classmethod
    def create(cls) -> "MessageSearchBudget":
        return cls(deadline=monotonic() + SEARCH_SECONDS)


class _MessageCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    session_id: str
    thread_id: str
    rollout_id: str | None
    query: str
    category: Literal["message", "tool_result"] = "message"
    direction: Literal["after", "before"] = "after"
    scopes: tuple[MessageSearchScope, ...] = ()
    view_id: str | None
    projection_epoch: int
    history_view_revision: int
    segment_index: int = Field(default=0, ge=0)
    ordinal: int | None = Field(default=0, ge=-1)
    text_offset: int | None = Field(default=0, ge=0)


def _cursor(
    session_id: str, thread_id: str, indexed: IndexedHistory | None,
    request: TurnMessageSearchRequest, *, segment_count: int,
) -> _MessageCursor:
    navigation = request.navigation
    direction = navigation.direction if navigation else "after"
    current = _MessageCursor(
        session_id=session_id, thread_id=thread_id,
        rollout_id=indexed.rollout_id if indexed else None, query=request.query,
        category=request.category, view_id=indexed.view_id if indexed else None,
        direction=direction, scopes=tuple(sorted(navigation.scopes)) if navigation else (),
        projection_epoch=indexed.projection_epoch if indexed else 1,
        history_view_revision=indexed.snapshot.manifest.history_view_revision if indexed else 0,
        segment_index=max(0, segment_count - 1) if direction == "before" else 0,
        ordinal=None if direction == "before" else 0,
        text_offset=None if direction == "before" else 0,
    )
    if request.cursor is None:
        return current
    try:
        raw = base64.b64decode(request.cursor + "=" * (-len(request.cursor) % 4), altchars=b"-_", validate=True)
        previous = _MessageCursor.model_validate_json(raw)
    except (ValueError, binascii.Error, ValidationError) as error:
        raise InvalidTurnCursorError("消息搜索 cursor 格式无效") from error
    for field in ("session_id", "thread_id", "query", "category", "direction", "scopes"):
        if getattr(previous, field) != getattr(current, field):
            raise InvalidTurnCursorError("消息搜索 cursor 不属于当前 owner 或查询")
    if previous.rollout_id is not None and current.rollout_id is not None and previous.rollout_id != current.rollout_id:
        raise InvalidTurnCursorError("消息搜索 cursor 不属于当前 Rollout")
    if (previous.rollout_id != current.rollout_id or previous.projection_epoch != current.projection_epoch
            or previous.history_view_revision != current.history_view_revision):
        raise StaleTurnCursorError(
            session_id=session_id, cursor_epoch=previous.projection_epoch,
            current_epoch=current.projection_epoch,
            cursor_history_view_revision=previous.history_view_revision,
            current_history_view_revision=current.history_view_revision,
        )
    if previous.view_id != current.view_id:
        raise InvalidTurnCursorError("消息搜索 cursor 不属于当前历史视图")
    if previous.segment_index >= segment_count:
        raise InvalidTurnCursorError("消息搜索 cursor 的历史段超出当前视图")
    return previous


@contextmanager
def _open_search_source(
    reader: RolloutContextReader, session_id: str, source: SharedForkSegment | IndexedHistory,
) -> Iterator[tuple[RolloutReadSnapshot, str, SharedForkSegment | None]]:
    if isinstance(source, SharedForkSegment):
        with reader.open_frozen_segment(session_id, source) as (snapshot, _chain):
            yield snapshot, source.view_id, source
    else:
        assert source.view_id is not None
        yield source.snapshot, source.view_id, None


def _searchable_text(item: CanonicalItemRecord) -> str:
    if item.source_manifest is not None and item.source_manifest.protection != "public":
        return ""
    return canonical_projection_content(item)


def search_messages(
    reader: RolloutContextReader, session_id: str, thread_id: str,
    indexed: IndexedHistory | None, request: TurnMessageSearchRequest,
    *, inherited: tuple[SharedForkSegment, ...],
    budget: MessageSearchBudget | None = None, tool_outputs: ToolOutputStore | None = None,
) -> TurnMessageSearchResultsDTO:
    budget = budget or MessageSearchBudget.create()
    deadline = budget.deadline
    sources: tuple[SharedForkSegment | IndexedHistory, ...] = inherited
    if indexed is not None and indexed.view_id is not None:
        sources = (*sources, indexed)
    state = _cursor(session_id, thread_id, indexed, request, segment_count=len(sources))
    reverse = state.direction == "before"
    initial_offset = None if reverse else 0
    result_limit = 1 if request.navigation else request.limit
    items: list[TurnMessageMatchDTO] = []
    scanned_items = scanned_bytes = 0
    reason = None
    anchor = request.navigation.anchor if request.navigation else None
    if anchor is not None and sources:
        for position in reversed(range(len(sources))):
            with _open_search_source(reader, session_id, sources[position]) as (snapshot, view_id, segment):
                ordinal = reader.read_message_search_anchor(
                    snapshot, view_id, item_id=anchor.item_id, turn_id=anchor.turn_id, frozen_segment=segment,
                )
                if ordinal is not None:
                    state.segment_index = position
                    state.ordinal = ordinal
                    state.text_offset = anchor.codepoint if anchor.codepoint is not None else initial_offset
                    break
        else:
            raise InvalidTurnCursorError("查找起点已不在当前 Thread 的历史视图")
    positions = range(state.segment_index, -1, -1) if reverse and sources else range(state.segment_index, len(sources))
    for position in positions:
        if position != state.segment_index:
            state.segment_index = position
            state.ordinal = None if reverse else 0
            state.text_offset = initial_offset
        if monotonic() >= deadline:
            reason = "deadline"
            break
        with _open_search_source(reader, session_id, sources[position]) as (snapshot, view_id, segment):
            try:
                rows = reader.read_message_search_candidates(
                    snapshot, view_id, lower_ordinal=0 if reverse else state.ordinal or 0,
                    upper_ordinal=state.ordinal if reverse else None, reverse=reverse, scopes=state.scopes,
                    limit=MAX_SEARCH_ITEMS - budget.scanned_items + 1, deadline=deadline, category=request.category,
                    frozen_segment=segment,
                )
            except TimeoutError:
                reason = "deadline"
                break
            for ordinal, item_id, turn_id, length in rows:
                if ordinal != state.ordinal:
                    state.ordinal, state.text_offset = ordinal, initial_offset
                if budget.scanned_items >= MAX_SEARCH_ITEMS:
                    reason = "scan_limit"
                    break
                if monotonic() >= deadline:
                    reason = "deadline"
                    break
                if length > MAX_SEARCH_BYTES:
                    reason = "item_size_limit"
                    break
                if budget.scanned_bytes + length > MAX_SEARCH_BYTES:
                    reason = "byte_limit"
                    break
                # 先按 catalog locator 计费，再沿原 canonical reader 核验并读取正文。
                scanned_items += 1
                scanned_bytes += length
                budget.scanned_items += 1
                budget.scanned_bytes += length
                item, = reader.read_canonical_items(snapshot, item_ids=[item_id])
                text = _searchable_text(item)
                if request.category == "tool_result" and (item.source_manifest is None or item.source_manifest.protection == "public"):
                    output = read_tool_result_output(
                        item, tool_outputs, MAX_SEARCH_BYTES - budget.scanned_bytes,
                        snapshot=snapshot,
                    )
                    if output is not None:
                        text, byte_count = output
                        if text is None:
                            reason = "item_size_limit" if length + byte_count > MAX_SEARCH_BYTES else "byte_limit"
                            break
                        scanned_bytes += byte_count
                        budget.scanned_bytes += byte_count
                offset = len(text) if state.text_offset is None else state.text_offset
                if offset > len(text):
                    raise InvalidTurnCursorError("消息搜索 cursor 的正文位置越界")
                state.ordinal, state.text_offset = ordinal, offset
                while offset <= len(text):
                    if monotonic() >= deadline:
                        reason = "deadline"
                        break
                    start = text.rfind(request.query, 0, offset) if reverse else text.find(request.query, offset)
                    if start < 0:
                        break
                    end = start + len(request.query)
                    preview_start = max(0, start - 40)
                    items.append(TurnMessageMatchDTO(
                        turn_id=turn_id,
                        message_id=item.projection_identity.projection_message_id if item.projection_identity else None,
                        role=cast(Literal["user", "assistant", "tool"], "tool" if request.category == "tool_result" else item.wire_role),
                        reference=TurnMessageReferenceDTO(
                            item_id=item_id, item_sequence=item.item_sequence,
                            start_codepoint=start, end_codepoint=end,
                            category=request.category,
                        ),
                        preview=text[preview_start:preview_start + PREVIEW_CODEPOINTS],
                        preview_start_codepoint=preview_start,
                        **(tool_result_identity(item) if request.category == "tool_result" else {}),
                    ))
                    offset = start if reverse else end
                    state.text_offset = offset
                    if len(items) >= result_limit:
                        reason = "result_limit"
                        break
                if reason is not None:
                    break
                state.ordinal, state.text_offset = ordinal + (-1 if reverse else 1), initial_offset
        if reason is not None:
            break
    complete = reason is None
    return TurnMessageSearchResultsDTO(
        session_id=session_id, thread_id=thread_id,
        items=items, complete=complete, limited_reason=reason,
        cursor=base64.urlsafe_b64encode(state.model_dump_json().encode()).decode().rstrip("=")
        if not complete and reason != "item_size_limit" else None,
        scanned_items=scanned_items, scanned_bytes=scanned_bytes,
    )


def verify_message_reference(
    reader: RolloutContextReader, indexed: IndexedHistory, turn_id: str,
    reference: TurnMessageReferenceDTO,
    *, tool_outputs: ToolOutputStore | None = None,
) -> TurnMessageLocationDTO:
    rows = [] if indexed.view_id is None else reader.read_message_search_candidates(
        indexed.snapshot, indexed.view_id, lower_ordinal=0, limit=1,
        deadline=monotonic() + SEARCH_SECONDS, item_id=reference.item_id,
        category=reference.category, frozen_segment=indexed.chain.frozen_segment,
    )
    if rows and rows[0][2] == turn_id and rows[0][3] <= MAX_SEARCH_BYTES:
        item, = reader.read_canonical_items(indexed.snapshot, item_ids=[reference.item_id])
        if item.item_sequence != reference.item_sequence:
            raise StaleTurnReferenceError(session_id=indexed.snapshot.session_id, turn_ids=[turn_id])
        text = _searchable_text(item)
        if reference.category == "tool_result" and (item.source_manifest is None or item.source_manifest.protection == "public"):
            try:
                output = read_tool_result_output(
                    item, tool_outputs, MAX_SEARCH_BYTES - rows[0][3],
                    snapshot=indexed.snapshot,
                )
            except (FileNotFoundError, ToolOutputChangedError) as error:
                raise StaleTurnReferenceError(session_id=indexed.snapshot.session_id, turn_ids=[turn_id]) from error
            if output is not None:
                text, _ = output
                if text is None:
                    raise StaleTurnReferenceError(session_id=indexed.snapshot.session_id, turn_ids=[turn_id])
        if reference.end_codepoint <= len(text):
            return TurnMessageLocationDTO(
                turn_id=turn_id, message_id=item.projection_identity.projection_message_id if item.projection_identity else None,
                role=cast(Literal["user", "assistant", "tool"], "tool" if reference.category == "tool_result" else item.wire_role),
                reference=reference, content=text,
                **(tool_result_identity(item) if reference.category == "tool_result" else {}),
            )
    raise StaleTurnReferenceError(session_id=indexed.snapshot.session_id, turn_ids=[turn_id])
