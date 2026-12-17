"""在同一 rollout 读快照中解析历史视图。"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from app.domain.session_catalog import SharedForkSegment
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    ContextChain,
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    ItemInspectionMetadata,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    HistorySnapshotBounds,
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)


@dataclass(frozen=True, slots=True)
class IndexedTurnSpan:
    turn_id: str
    first_sequence: int
    last_sequence: int
    ordinal: int
    root_logical_item_ordinal: int | None


@dataclass(frozen=True, slots=True)
class IndexedHistory:
    rollout_id: str
    projection_epoch: int
    view_id: str | None
    snapshot: RolloutReadSnapshot
    chain: ContextChain


@dataclass(frozen=True, slots=True)
class HistorySlice:
    history: IndexedHistory
    bounds: HistorySnapshotBounds
    turn_offset: int
    item_offset: int

    def owns_turn(self, ordinal: int) -> bool:
        return (
            self.turn_offset
            < ordinal
            <= self.turn_offset + (self.bounds.upper_turn_ordinal or 0)
        )

    def turn_row(
        self, row: tuple[str, int, int, int, int]
    ) -> tuple[str, int, int, int, int]:
        turn_id, first, last, ordinal, root = row
        return turn_id, first, last, ordinal + self.turn_offset, root + self.item_offset


class HistoryReadView:
    """目标历史坐标由冻结段的上界和本地增量组成，正文仍归各自的快照。"""

    def __init__(
        self,
        reader: RolloutContextReader,
        *,
        thread_id: str,
        local: IndexedHistory | None,
        inherited: Sequence[IndexedHistory] = (),
    ) -> None:
        self.reader = reader
        self.local = local
        self.thread_id = thread_id
        self.checkpoint_ns = local.snapshot.checkpoint_ns if local else ""
        self.rollout_id = (
            f"fork:{thread_id}" if inherited else local.rollout_id if local else ""
        )
        self.projection_epoch = local.projection_epoch if local else 1
        self.revision = local.snapshot.manifest.history_view_revision if local else 0
        self.view_id = (
            local.view_id
            if local and local.view_id
            else f"fork:{thread_id}"
            if inherited
            else None
        )
        self.shared = bool(inherited)
        slices: list[HistorySlice] = []
        turn_offset = item_offset = 0
        histories = (*inherited, local) if local and local.view_id else inherited
        for history in histories:
            bounds = reader.read_history_snapshot_bounds(
                history.snapshot, history.chain
            )
            if (
                bounds.view_id != history.view_id
                or bounds.history_view_revision
                != history.snapshot.manifest.history_view_revision
            ):
                raise RuntimeError(
                    "rollout history bounds 与同一 snapshot 的 view owner 不一致"
                )
            slices.append(HistorySlice(history, bounds, turn_offset, item_offset))
            turn_offset += bounds.upper_turn_ordinal or 0
            if bounds.upper_logical_item_ordinal is not None:
                item_offset += bounds.upper_logical_item_ordinal + 1
        self.slices = tuple(slices)
        self.upper_turn = turn_offset or None
        self.upper_item = item_offset - 1 if item_offset else None
        self.local_slice = slices[-1] if local and local.view_id else None

    def turn_page(
        self,
        *,
        direction: str,
        anchor_ordinal: int | None,
        upper_ordinal: int | None,
        limit: int,
    ) -> tuple[list[tuple[str, int, int, int, int]], bool]:
        reverse = direction in {"tail", "before"}
        result = []
        if upper_ordinal is None:
            return result, False
        for part in reversed(self.slices) if reverse else self.slices:
            upper = min(
                upper_ordinal - part.turn_offset, part.bounds.upper_turn_ordinal or 0
            )
            anchor = (
                anchor_ordinal - part.turn_offset
                if anchor_ordinal is not None
                else None
            )
            if upper < 1 or (
                anchor is not None
                and (
                    direction == "before"
                    and anchor <= 1
                    or direction == "after"
                    and anchor >= upper
                )
            ):
                continue
            # 页满时只探测更早或更晚的下一段是否还有一个候选。
            remaining = limit - len(result)
            rows, more = self.reader.read_context_turn_page(
                part.history.snapshot,
                part.history.chain,
                direction=direction,
                anchor_ordinal=max(0, anchor) if anchor is not None else None,
                upper_ordinal=upper,
                limit=max(remaining, 1),
            )
            if not remaining:
                if rows:
                    return result, True
                continue
            projected = [part.turn_row(row) for row in rows]
            if reverse:
                result[:0] = projected
            else:
                result.extend(projected)
            if more:
                return result, True
        return result, False

    def turn_ids(self, ids: Sequence[str]) -> list[tuple[str, int, int, int, int]]:
        pending = list(ids)
        rows = []
        for part in reversed(self.slices):
            found = self.reader.read_context_turn_ids(
                part.history.snapshot, part.history.chain, pending
            )
            rows.extend(part.turn_row(row) for row in found)
            found_ids = {row[0] for row in found}
            pending = [turn_id for turn_id in pending if turn_id not in found_ids]
            if not pending:
                break
        return rows

    def queued_turn_roots(self, ids: Sequence[str]) -> list[tuple[str, int, int]]:
        if self.local_slice is None:
            return []
        return [
            (turn_id, sequence, ordinal + self.local_slice.turn_offset)
            for turn_id, sequence, ordinal in self.reader.read_queued_turn_roots(
                self.local_slice.history.snapshot, ids
            )
        ]

    @property
    def local_item_offset(self) -> int:
        return self.local_slice.item_offset if self.local_slice else 0

    def existing_turn_ids(self, ids: Sequence[str]) -> set[str]:
        if self.local_slice is None:
            return set()
        return self.reader.read_existing_turn_ids(self.local_slice.history.snapshot, ids)

    def turn_window(
        self, first: IndexedTurnSpan, last: IndexedTurnSpan
    ) -> tuple[int | None, int | None]:
        # 独立执行的分页只使用本地增量。继承段的上界仍能作为后续读取的起点。
        part = self.local_slice
        if part is None or last.ordinal <= part.turn_offset:
            last_part = next(
                part for part in self.slices if part.owns_turn(last.ordinal)
            )
            upper = last_part.bounds.upper_logical_item_ordinal
            return (
                first.root_logical_item_ordinal,
                upper + last_part.item_offset if upper is not None else None,
            )
        history = part.history
        window = self.reader.resolve_context_turn_item_window(
            history.snapshot,
            history.chain,
            first_logical_turn_ordinal=max(first.ordinal - part.turn_offset, 1),
            last_logical_turn_ordinal=last.ordinal - part.turn_offset,
        )
        lower, upper = (
            window.lower_logical_item_ordinal,
            window.upper_logical_item_ordinal,
        )
        return (
            first.root_logical_item_ordinal
            if first.ordinal <= part.turn_offset
            else lower + part.item_offset
            if lower is not None
            else None,
            upper + part.item_offset if upper is not None else None,
        )

    def find_item(
        self, item_id: str
    ) -> tuple[HistorySlice, ItemInspectionMetadata] | None:
        for part in reversed(self.slices):
            history = part.history
            row = self.reader.inspect_item_metadata(
                history.snapshot, history.chain, item_id=item_id, message_id=None
            )
            if row is not None:
                return part, row
        return None

    def item_position(self, part: HistorySlice, item_id: str) -> tuple[int, str | None]:
        ordinal, turn_id = self.reader.read_item_position(
            part.history.snapshot, part.history.chain, item_id
        )
        return ordinal + part.item_offset, turn_id


class IndexedHistorySnapshots:
    def __init__(self, context_reader: RolloutContextReader) -> None:
        self._context_reader = context_reader

    def inherited_item_offset(self, session_id: str, thread_id: str) -> int:
        """实时标记只需要继承段的坐标上界，无需读取 Turn 或正文。"""
        offset = 0
        for segment in self._context_reader.shared_fork_segments(session_id, thread_id):
            with self._context_reader.open_frozen_segment(session_id, segment) as (source, chain):
                upper = self._context_reader.read_history_snapshot_bounds(source, chain).upper_logical_item_ordinal
                if upper is not None:
                    offset += upper + 1
        return offset

    @contextmanager
    def view(self, session_id: str, thread_id: str) -> Iterator[HistoryReadView]:
        with ExitStack() as scope:
            local = self.read(session_id, thread_id)
            if local is not None:
                scope.enter_context(local.snapshot)
            inherited = [
                self._open_slice(scope, session_id, segment)
                for segment in self._context_reader.shared_fork_segments(
                    session_id, thread_id
                )
            ]
            yield HistoryReadView(
                self._context_reader,
                thread_id=thread_id,
                local=local,
                inherited=inherited,
            )

    def _open_slice(
        self, scope: ExitStack, session_id: str, segment: SharedForkSegment
    ) -> IndexedHistory:
        snapshot, chain = scope.enter_context(
            self._context_reader.open_frozen_segment(session_id, segment)
        )
        return IndexedHistory(
            segment.rollout_id,
            snapshot.projection_epoch,
            segment.view_id,
            snapshot,
            chain,
        )

    def read(
        self,
        session_id: str,
        thread_id: str,
    ) -> IndexedHistory | None:
        try:
            snapshot = self._context_reader.open_snapshot(session_id, thread_id)
        except RolloutNotMaterializedError:
            return None
        try:
            if (snapshot.session_id, snapshot.thread_id) != (session_id, thread_id):
                raise ValueError("history snapshot 与请求 Session/thread owner 不一致")
            # active view 已由单次索引查询解析；直接消费当前事务，避免重复定位及跨请求缓存失效管理。
            chain = self._context_reader.resolve_chain(snapshot)
            return IndexedHistory(
                rollout_id=snapshot.manifest.rollout_id,
                projection_epoch=snapshot.manifest.projection_epoch,
                view_id=self._context_reader.context_view_id(chain),
                snapshot=snapshot,
                chain=chain,
            )
        except Exception:
            snapshot.close()
            raise
