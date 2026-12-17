"""在目标历史坐标上执行有界分页。"""

from __future__ import annotations

from app.core.history_loading import (
    HistoryLoadingConfig,
    default_history_loading_config,
)
from app.schemas.internal_v2.turn import (
    TurnCursorDTO,
    TurnHistoryLoadRequest,
    TurnHistoryPageDTO,
    TurnInclude,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    InternalExecutionHistoryPage,
)
from app.services.infrastructure.rollout_history.cursor import HistoryCursorMixin
from app.services.infrastructure.rollout_history.errors import (
    InvalidTurnCursorError,
    StaleTurnReferenceError,
)
from app.services.infrastructure.rollout_history.snapshot import (
    HistoryReadView,
    IndexedTurnSpan,
)

_INTERNAL_HISTORY_PAGE_LIMIT = 256


class HistoryPageReadMixin(HistoryCursorMixin):
    def _load_indexed_history(
        self,
        session_id: str,
        request: TurnHistoryLoadRequest,
        indexed: HistoryReadView,
        *,
        policy: HistoryLoadingConfig | None,
        located_tool_call_id: str | None = None,
        located_item_position: tuple[int, str | None] | None = None,
    ) -> TurnHistoryPageDTO:
        projection_epoch = indexed.projection_epoch
        configured = policy or default_history_loading_config()
        if (
            request.turn_ids is not None
            and request.cursor is not None
            and "activity_outline" not in (request.include or ())
        ):
            raise InvalidTurnCursorError("按 turn_ids 加载详情不能使用历史分页游标")
        decoded_cursor = self._decode_cursor(
            session_id=session_id,
            thread_id=indexed.thread_id,
            checkpoint_ns=indexed.checkpoint_ns,
            rollout_id=indexed.rollout_id,
            projection_epoch=projection_epoch,
            view_id=indexed.view_id,
            history_view_revision=indexed.revision,
            turn_read_upper_bound=indexed.upper_turn,
            logical_item_read_upper_bound=indexed.upper_item,
            expected_direction=(
                "before"
                if request.direction in {"before", "older"}
                else request.direction
                if request.direction == "after"
                else None
            ),
            cursor=request.cursor,
        )
        binding = self._cursor_binding(
            request,
            configured,
            decoded_cursor,
            history_view_revision=indexed.revision,
            turn_read_upper_bound=indexed.upper_turn,
            logical_item_read_upper_bound=indexed.upper_item,
        )
        if indexed.view_id is None:
            return TurnHistoryPageDTO(
                items=[],
                next_cursor=None,
                has_more=False,
                before_cursor=None,
                after_cursor=None,
                projection_epoch=projection_epoch,
            )
        include = binding.effective_include

        if binding.query_mode == "activity" and binding.activity_turn_id is not None:
            rows = indexed.turn_ids([binding.activity_turn_id])
            if not rows:
                raise StaleTurnReferenceError(
                    session_id=session_id, turn_ids=[binding.activity_turn_id]
                )
            part = next(part for part in indexed.slices if part.owns_turn(rows[0][3]))
            history = part.history
            projections = self._context_reader.read_turn_projections(
                history.snapshot,
                history.chain,
                [binding.activity_turn_id],
                outline=True,
                activity_limit=_INTERNAL_HISTORY_PAGE_LIMIT,
                activity_before=decoded_cursor.logical_item_ordinal - part.item_offset
                if decoded_cursor
                else None,
            )
            page = self._project_page(
                session_id,
                indexed,
                [self._span_from_row(rows[0])],
                include=include,
                next_cursor=None,
                has_more=False,
                projection_epoch=projection_epoch,
                activity_limit=_INTERNAL_HISTORY_PAGE_LIMIT,
                projections=projections,
            )
            continuation = projections[binding.activity_turn_id].get(
                "activity_continuation"
            )
            if continuation is not None:
                cursor = self._indexed_before_cursor(
                    session_id,
                    indexed,
                    binding=binding,
                    stage=decoded_cursor.stage + 1 if decoded_cursor else 1,
                    turn_ordinal=None,
                    logical_item_ordinal=continuation + part.item_offset,
                )
                return page.model_copy(
                    update={
                        "before_cursor": cursor,
                        "has_before": True,
                        "next_cursor": cursor,
                        "has_more": True,
                    }
                )
            return page

        if binding.execution_id is not None:
            item_ids = tuple(request.item_ids) if request.item_ids is not None else None
            internal_page = self._read_internal_page(
                indexed,
                include=include,
                direction="before",
                anchor_logical_item_ordinal=decoded_cursor.logical_item_ordinal
                if decoded_cursor
                else None,
                lower_logical_item_ordinal=None,
                upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
                snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
                execution_id=binding.execution_id,
                item_ids=item_ids,
            )
            before_cursor = (
                self._indexed_before_cursor(
                    session_id,
                    indexed,
                    binding=binding,
                    stage=0,
                    turn_ordinal=None,
                    logical_item_ordinal=internal_page.entries[0].logical_item_ordinal
                    + indexed.local_item_offset,
                )
                if internal_page.has_more
                else None
            )
            return self._project_page(
                session_id,
                indexed,
                [],
                include=include,
                next_cursor=before_cursor,
                has_more=internal_page.has_more,
                before_cursor=before_cursor,
                has_before=internal_page.has_more,
                projection_epoch=projection_epoch,
                internal_entries=internal_page.entries,
                item_ids=item_ids,
                anchor_context=request.anchor_context,
            )

        if request.turn_ids is not None:
            rows = indexed.turn_ids(
                request.turn_ids,
            )
            by_turn_id = {row[0]: self._span_from_row(row) for row in rows}
            missing = [
                turn_id for turn_id in request.turn_ids if turn_id not in by_turn_id
            ]
            if missing:
                for turn_id, sequence, ordinal in indexed.queued_turn_roots(missing):
                    by_turn_id[turn_id] = IndexedTurnSpan(
                        turn_id, sequence, sequence, ordinal, None
                    )
                missing = [turn_id for turn_id in missing if turn_id not in by_turn_id]
            if missing:
                known_turns = indexed.existing_turn_ids(missing)
                stale = [turn_id for turn_id in missing if turn_id in known_turns]
                if stale:
                    raise StaleTurnReferenceError(
                        session_id=session_id,
                        turn_ids=stale,
                    )
                raise KeyError(f"rollout Turn 不存在: {missing}")
            selected = [by_turn_id[turn_id] for turn_id in request.turn_ids]
            return self._project_page(
                session_id,
                indexed,
                selected,
                include=include,
                tool_call_ids=tuple(request.tool_call_ids or ()),
                item_ids=tuple(request.item_ids)
                if request.item_ids is not None
                else None,
                next_cursor=None,
                has_more=False,
                projection_epoch=projection_epoch,
            )

        stage = decoded_cursor.stage if decoded_cursor is not None else 0
        if request.direction == "tail":
            limit = self._bounded_limit(request.turns, configured.initial_turns)
            turn_rows, turn_has_more = indexed.turn_page(
                direction="tail",
                anchor_ordinal=None,
                upper_ordinal=indexed.upper_turn,
                limit=limit,
            )
            internal_page = self._read_internal_page(
                indexed,
                include=include,
                direction="before",
                anchor_logical_item_ordinal=None,
                lower_logical_item_ordinal=None,
                upper_logical_item_ordinal=indexed.upper_item,
                snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
            )
            selected = [self._span_from_row(row) for row in turn_rows]
            has_before = turn_has_more or internal_page.has_more
            before_cursor = (
                self._indexed_before_cursor(
                    session_id,
                    indexed,
                    binding=binding,
                    stage=0,
                    turn_ordinal=(
                        selected[0].ordinal if turn_has_more and selected else None
                    ),
                    logical_item_ordinal=(
                        internal_page.entries[0].logical_item_ordinal
                        + indexed.local_item_offset
                        if internal_page.has_more and internal_page.entries
                        else None
                    ),
                )
                if has_before
                else None
            )
            return self._project_page(
                session_id,
                indexed,
                selected,
                include=include,
                next_cursor=before_cursor,
                has_more=has_before,
                before_cursor=before_cursor,
                has_before=has_before,
                projection_epoch=projection_epoch,
                internal_entries=internal_page.entries,
            )

        if request.direction in {"before", "older", "head", "after"}:
            is_before = request.direction in {"before", "older"}
            direction = (
                "before"
                if is_before
                else "head"
                if request.direction == "head"
                else "after"
            )
            default_limit = (
                binding.window_before_turns or configured.anchor_before_turns
                if is_before
                else binding.window_after_turns or configured.anchor_after_turns
            )
            limit = self._bounded_limit(request.turns, default_limit)
            lane_active = (
                decoded_cursor is None or decoded_cursor.turn_ordinal is not None
            )
            if request.direction == "head" and decoded_cursor is not None:
                lane_active = False
            if indexed.upper_turn is None or not lane_active:
                turn_rows, turn_has_more = [], False
            else:
                anchor = (
                    decoded_cursor.turn_ordinal
                    if decoded_cursor is not None
                    else indexed.upper_turn + 1
                    if is_before
                    else 0
                )
                turn_rows, turn_has_more = indexed.turn_page(
                    direction=direction,
                    anchor_ordinal=anchor if direction != "head" else None,
                    upper_ordinal=indexed.upper_turn,
                    limit=limit,
                )
            internal_lane_active = (
                decoded_cursor is None
                or decoded_cursor.logical_item_ordinal is not None
            )
            internal_page = (
                self._read_internal_page(
                    indexed,
                    include=include,
                    direction="before" if is_before else "after",
                    anchor_logical_item_ordinal=(
                        decoded_cursor.logical_item_ordinal
                        if decoded_cursor is not None
                        else None
                    ),
                    lower_logical_item_ordinal=None,
                    upper_logical_item_ordinal=indexed.upper_item,
                    snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
                )
                if internal_lane_active
                else InternalExecutionHistoryPage(entries=(), has_more=False)
            )
            selected = [self._span_from_row(row) for row in turn_rows]
            has_more = turn_has_more or internal_page.has_more
            next_cursor = None
            if has_more:
                turn_anchor = (
                    (selected[0].ordinal if is_before else selected[-1].ordinal)
                    if turn_has_more and selected
                    else None
                )
                item_anchor = (
                    (
                        internal_page.entries[0].logical_item_ordinal
                        + indexed.local_item_offset
                        if is_before
                        else internal_page.entries[-1].logical_item_ordinal
                        + indexed.local_item_offset
                    )
                    if internal_page.has_more and internal_page.entries
                    else None
                )
                cursor_builder = (
                    self._indexed_before_cursor
                    if is_before
                    else self._indexed_after_cursor
                )
                next_cursor = cursor_builder(
                    session_id,
                    indexed,
                    binding=binding,
                    stage=stage + (1 if decoded_cursor is not None else 0),
                    turn_ordinal=turn_anchor,
                    logical_item_ordinal=item_anchor,
                )
            return self._project_page(
                session_id,
                indexed,
                selected,
                include=include,
                next_cursor=next_cursor,
                has_more=has_more,
                before_cursor=next_cursor if is_before else None,
                after_cursor=next_cursor if not is_before else None,
                has_before=has_more if is_before else False,
                has_after=has_more if not is_before else False,
                projection_epoch=projection_epoch,
                internal_entries=internal_page.entries,
            )

        if request.direction == "around":
            if binding.anchor_item_id is not None:
                if located_item_position is None:
                    hit = indexed.find_item(binding.anchor_item_id)
                    if hit is None:
                        raise KeyError(
                            f"当前 view 中没有 Item: {binding.anchor_item_id}"
                        )
                    located_item_position = indexed.item_position(
                        hit[0], binding.anchor_item_id
                    )
                item_ordinal, nearby_turn_id = located_item_position
                before_count = binding.window_before_turns
                after_count = binding.window_after_turns
                turn_rows = indexed.turn_ids([nearby_turn_id]) if nearby_turn_id else []
                selected = [self._span_from_row(row) for row in turn_rows]
                before_more = after_more = False
                if selected:
                    anchor = selected[0].ordinal
                    before_rows, before_more = indexed.turn_page(
                        direction="before",
                        anchor_ordinal=anchor,
                        upper_ordinal=indexed.upper_turn,
                        limit=before_count or 1,
                    )
                    after_rows, after_more = indexed.turn_page(
                        direction="after",
                        anchor_ordinal=anchor,
                        upper_ordinal=indexed.upper_turn,
                        limit=after_count or 1,
                    )
                    before_more = before_more if before_count else bool(before_rows)
                    after_more = after_more if after_count else bool(after_rows)
                    selected = [
                        *[
                            self._span_from_row(row)
                            for row in before_rows[:before_count]
                        ],
                        *selected,
                        *[self._span_from_row(row) for row in after_rows[:after_count]],
                    ]
                # Item 周围独立取两半，零 Turn 和大于256条的内部历史同样可精确定位。
                before_page = self._read_internal_page(
                    indexed,
                    include=include,
                    direction="before",
                    anchor_logical_item_ordinal=item_ordinal + 1,
                    lower_logical_item_ordinal=None,
                    upper_logical_item_ordinal=indexed.upper_item,
                    snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
                    limit=128,
                )
                after_page = self._read_internal_page(
                    indexed,
                    include=include,
                    direction="after",
                    anchor_logical_item_ordinal=item_ordinal,
                    lower_logical_item_ordinal=None,
                    upper_logical_item_ordinal=indexed.upper_item,
                    snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
                    limit=128,
                )
                has_before = before_more or before_page.has_more
                has_after = after_more or after_page.has_more
                before_cursor = (
                    self._indexed_before_cursor(
                        session_id,
                        indexed,
                        binding=binding,
                        stage=0,
                        turn_ordinal=selected[0].ordinal if before_more else None,
                        logical_item_ordinal=before_page.entries[0].logical_item_ordinal
                        + indexed.local_item_offset
                        if before_page.has_more
                        else None,
                    )
                    if has_before
                    else None
                )
                after_cursor = (
                    self._indexed_after_cursor(
                        session_id,
                        indexed,
                        binding=binding,
                        stage=0,
                        turn_ordinal=selected[-1].ordinal if after_more else None,
                        logical_item_ordinal=after_page.entries[-1].logical_item_ordinal
                        + indexed.local_item_offset
                        if after_page.has_more
                        else None,
                    )
                    if has_after
                    else None
                )
                return self._project_page(
                    session_id,
                    indexed,
                    selected,
                    include=include,
                    next_cursor=None,
                    has_more=False,
                    before_cursor=before_cursor,
                    after_cursor=after_cursor,
                    has_before=has_before,
                    has_after=has_after,
                    projection_epoch=projection_epoch,
                    internal_entries=(*before_page.entries, *after_page.entries),
                )
            if binding.anchor_turn_id is not None:
                anchor_rows = indexed.turn_ids(
                    [binding.anchor_turn_id],
                )
                if not anchor_rows:
                    known_turns = indexed.existing_turn_ids([binding.anchor_turn_id])
                    if binding.anchor_turn_id in known_turns:
                        raise StaleTurnReferenceError(
                            session_id=session_id,
                            turn_ids=[binding.anchor_turn_id],
                        )
                    raise KeyError(f"rollout Turn 不存在: {binding.anchor_turn_id}")
                anchor = anchor_rows[0][3]
            else:
                raise InvalidTurnCursorError("window 历史游标缺少冻结 anchor_turn_id")
            before = binding.window_before_turns
            after = binding.window_after_turns
            if before is None or after is None:
                raise InvalidTurnCursorError("window 历史游标缺少冻结窗口")
            before_rows, before_more = (
                indexed.turn_page(
                    direction="before",
                    anchor_ordinal=anchor,
                    upper_ordinal=indexed.upper_turn,
                    limit=before or 1,
                )
                if indexed.upper_turn is not None
                else ([], False)
            )
            after_rows, after_more = (
                indexed.turn_page(
                    direction="after",
                    anchor_ordinal=anchor,
                    upper_ordinal=indexed.upper_turn,
                    limit=after or 1,
                )
                if indexed.upper_turn is not None
                else ([], False)
            )
            anchor_span = self._span_from_row(anchor_rows[0])
            before_selected = (
                [self._span_from_row(row) for row in before_rows] if before else []
            )
            after_selected = (
                [self._span_from_row(row) for row in after_rows] if after else []
            )
            before_has_more = before_more if before else bool(before_rows)
            after_has_more = after_more if after else bool(after_rows)
            selected = [*before_selected, anchor_span, *after_selected]
            turn_before_anchor = (
                before_selected[0].ordinal if before_selected else anchor_span.ordinal
            )
            turn_after_anchor = (
                after_selected[-1].ordinal if after_selected else anchor_span.ordinal
            )
            window_lower, window_upper = indexed.turn_window(selected[0], selected[-1])
            internal_page = self._read_internal_page(
                indexed,
                include=include,
                direction="after",
                anchor_logical_item_ordinal=None,
                lower_logical_item_ordinal=window_lower,
                upper_logical_item_ordinal=window_upper,
                snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
            )
            internal_before = False
            internal_after = internal_page.has_more
            before_item_anchor: int | None = None
            after_item_anchor: int | None = None
            if window_lower is not None:
                before_internal = self._read_internal_page(
                    indexed,
                    include=include,
                    direction="before",
                    anchor_logical_item_ordinal=(window_lower),
                    lower_logical_item_ordinal=None,
                    upper_logical_item_ordinal=indexed.upper_item,
                    snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
                    limit=1,
                )
                internal_before = bool(before_internal.entries)
                if internal_before:
                    before_item_anchor = window_lower
                after_internal = (
                    self._read_internal_page(
                        indexed,
                        include=include,
                        direction="after",
                        anchor_logical_item_ordinal=(window_upper),
                        lower_logical_item_ordinal=None,
                        upper_logical_item_ordinal=indexed.upper_item,
                        snapshot_upper_logical_item_ordinal=binding.logical_item_read_upper_bound,
                        limit=1,
                    )
                    if window_upper is not None
                    else InternalExecutionHistoryPage(
                        entries=(),
                        has_more=False,
                    )
                )
                internal_after = internal_after or bool(after_internal.entries)
                if internal_page.has_more and internal_page.entries:
                    after_item_anchor = (
                        internal_page.entries[-1].logical_item_ordinal
                        + indexed.local_item_offset
                    )
                elif after_internal.entries:
                    after_item_anchor = window_upper
            has_before = before_has_more or internal_before
            has_after = after_has_more or internal_after
            before_cursor = (
                self._indexed_before_cursor(
                    session_id,
                    indexed,
                    binding=binding,
                    stage=0,
                    turn_ordinal=turn_before_anchor if before_has_more else None,
                    logical_item_ordinal=before_item_anchor,
                )
                if has_before
                else None
            )
            after_cursor = (
                self._indexed_after_cursor(
                    session_id,
                    indexed,
                    binding=binding,
                    stage=0,
                    turn_ordinal=turn_after_anchor if after_has_more else None,
                    logical_item_ordinal=after_item_anchor,
                )
                if has_after
                else None
            )
            return self._project_page(
                session_id,
                indexed,
                selected,
                include=tuple(dict.fromkeys((*include, "tool_call", "tool_result")))
                if located_tool_call_id
                else include,
                tool_call_ids=(located_tool_call_id,) if located_tool_call_id else (),
                anchor_context=request.anchor_context,
                context_turn_id=request.anchor_turn_id
                if request.anchor_context
                else None,
                next_cursor=None,
                has_more=False,
                before_cursor=before_cursor,
                after_cursor=after_cursor,
                has_before=has_before,
                has_after=has_after,
                projection_epoch=projection_epoch,
                internal_entries=internal_page.entries,
            )

        raise InvalidTurnCursorError(f"不支持的历史方向: {request.direction}")

    def _read_internal_page(
        self,
        indexed: HistoryReadView,
        *,
        include: tuple[TurnInclude, ...],
        direction: str,
        anchor_logical_item_ordinal: int | None,
        lower_logical_item_ordinal: int | None,
        upper_logical_item_ordinal: int | None,
        snapshot_upper_logical_item_ordinal: int | None,
        limit: int = _INTERNAL_HISTORY_PAGE_LIMIT,
        execution_id: str | None = None,
        item_ids: tuple[str, ...] | None = None,
    ) -> InternalExecutionHistoryPage:
        part = indexed.local_slice
        if (
            "internal" not in include
            or part is None
            or upper_logical_item_ordinal is None
            or upper_logical_item_ordinal < part.item_offset
        ):
            return InternalExecutionHistoryPage(entries=(), has_more=False)
        if (
            direction == "before"
            and anchor_logical_item_ordinal is not None
            and anchor_logical_item_ordinal <= part.item_offset
        ):
            return InternalExecutionHistoryPage(entries=(), has_more=False)
        offset = part.item_offset
        return self._context_reader.read_internal_execution_history_page(
            part.history.snapshot,
            part.history.chain,
            direction=direction,
            anchor_logical_item_ordinal=anchor_logical_item_ordinal - offset
            if anchor_logical_item_ordinal is not None
            and anchor_logical_item_ordinal >= offset
            else None,
            lower_logical_item_ordinal=max(0, lower_logical_item_ordinal - offset)
            if lower_logical_item_ordinal is not None
            else None,
            upper_logical_item_ordinal=upper_logical_item_ordinal - offset,
            snapshot_upper_logical_item_ordinal=snapshot_upper_logical_item_ordinal
            - offset
            if snapshot_upper_logical_item_ordinal is not None
            else None,
            limit=limit,
            execution_id=execution_id,
            **({"item_ids": item_ids} if item_ids is not None else {}),
            # 摘要也需要活动身份，才能展开只有普通思考的内部执行；不先读取其正文。
            outline="activity_outline" in include
            or (
                bool(
                    {
                        "reasoning_summary",
                        "tool_summary",
                        "final_response",
                    }.intersection(include)
                )
                and not {
                    "text",
                    "assistant",
                    "assistant_text",
                    "reasoning_detail",
                    "tool_call",
                    "tool_result",
                }.intersection(include)
            ),
        )

    @staticmethod
    def _span_from_row(row: tuple[str, int, int, int, int]) -> IndexedTurnSpan:
        return IndexedTurnSpan(
            turn_id=row[0],
            first_sequence=row[1],
            last_sequence=row[2],
            ordinal=row[3],
            root_logical_item_ordinal=row[4],
        )

    @staticmethod
    def _bounded_limit(requested: int | None, configured: int) -> int:
        return min(requested or configured, 64)

    @staticmethod
    def _anchor_ordinal(cursor: TurnCursorDTO | None, default: int) -> int:
        if cursor is None:
            return default
        return cursor.turn_ordinal if cursor.turn_ordinal is not None else default
