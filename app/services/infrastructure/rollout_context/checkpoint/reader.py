"""rollout context 的统一只读入口。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Literal

from langchain_core.messages import BaseMessage

from app.domain.itemized.records import CanonicalItemRecord
from app.domain.session_catalog import SharedForkSegment
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    frozen_missing_tool_item_ids,
)
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    ContextNoticeMetadata,
    context_notice_metadata,
    first_frozen_execution_call,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    ItemInspectionMetadata,
    inspect_item_metadata,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_recovery import (
    AvailableItems,
    ItemReadGap,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_search import (
    message_search_anchor_ordinal,
    message_search_candidates,
    tool_result_metadata,
)
from app.services.infrastructure.rollout_context.storage.catalog.tool_result_identity import (
    _same_tool_result_payload,
    _select_existing_tool_result,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    ContextTurnItemWindow,
    HistorySnapshotBounds,
    InternalExecutionHistoryPage,
    RolloutCheckpointIndex,
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
    RolloutTurnAnchor,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore


@dataclass(frozen=True, slots=True)
class ContextChain:
    """同一 snapshot 中 active view 或冻结 checkpoint 的逻辑 boundary 链。"""

    message_sequence: int
    ranges: tuple[tuple[str, int, int], ...]
    frozen_segment: SharedForkSegment | None = None


class RolloutContextReader:
    """统一执行 projection、detail 和 full 三种 context 读取。

    `RolloutContextStore` 只在本类内部提供 SQLite/JSONL 低层 primitive。调用方
    必须先取得一个 snapshot，再通过本类解析逻辑引用链，避免不同读取路径
    各自实现 boundary、branch 或 offset 定位。
    """

    def __init__(self, storage: RolloutContextStore) -> None:
        self._storage = storage

    @property
    def workspace_id(self) -> str:
        return self._storage.storage.workspace_id

    def read_context_notices(self, snapshot: RolloutReadSnapshot, chain: ContextChain, *,
                             turn_ids: list[str], execution_ids: list[str],
                             after: tuple[int, int] = (0, -1),
                             call_upper_bound: int | None = None,
                             model_call_id: str | None = None, anchor: str | None = None,
                             through_model_call_id: str | None = None) -> list[ContextNoticeMetadata]:
        return context_notice_metadata(snapshot.connection,
            self.context_view_id(chain), turn_ids=turn_ids, execution_ids=execution_ids,
            after=after, call_upper_bound=call_upper_bound, model_call_id=model_call_id, anchor=anchor,
            through_model_call_id=through_model_call_id, frozen_segment=chain.frozen_segment)

    @asynccontextmanager
    async def read_lease(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        allow_unmaterialized: bool = False,
    ) -> AsyncIterator[None]:
        """异步等待统一准入，内部同步 snapshot 在同一 Task 内重入。"""
        async with self._storage.storage.read_lease(
            session_id, thread_id, checkpoint_ns, allow_unmaterialized=allow_unmaterialized,
        ):
            yield

    def open_snapshot(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        validate_integrity: bool = False,
        active_prefix: bool = False,
    ) -> RolloutReadSnapshot:
        return self._storage.storage.open_read_snapshot(
            session_id,
            thread_id,
            checkpoint_ns,
            validate_integrity=validate_integrity, active_prefix=active_prefix,
        )

    @contextmanager
    def checkpoint_snapshot(
        self, session_id: str, thread_id: str, checkpoint_ns: str,
    ) -> Iterator[RolloutReadSnapshot | None]:
        """同次同步读取的索引、冻结消息和 pending 引用共用已验证的 Thread 定位。"""
        with self._storage.storage._path_resolver.thread_resolution_scope():
            try:
                # 精确恢复先验证物理定位，不能把错位的消息关联当作缺失的图状态。
                snapshot = self._storage.storage.open_read_snapshot(
                    session_id, thread_id, checkpoint_ns, allow_damaged_locator=False,
                )
            except RolloutNotMaterializedError:
                yield None
                return
            with snapshot:
                yield snapshot

    def latest_checkpoint(
        self,
        snapshot: RolloutReadSnapshot,
        checkpoint_id: str | None = None,
    ) -> RolloutCheckpointIndex | None:
        return self._storage.checkpoints.latest_checkpoint(
            snapshot.session_id,
            snapshot.thread_id,
            snapshot.checkpoint_ns,
            checkpoint_id,
            snapshot=snapshot,
        )

    def active_view_id(self, snapshot: RolloutReadSnapshot) -> str | None:
        return self._storage.checkpoints.active_view_id(snapshot)

    def resolve_chain(
        self,
        snapshot: RolloutReadSnapshot,
        message_sequence: int | None = None,
    ) -> ContextChain:
        """无序号时读取 active view，指定序号时读取冻结 checkpoint view。"""
        ranges = self._storage.checkpoints.resolve_context_chain_ranges(
            snapshot,
            message_sequence,
        )
        return ContextChain(
            message_sequence=(
                snapshot.manifest.committed_sequence
                if message_sequence is None
                else message_sequence
            ),
            ranges=ranges,
        )

    def read_full_messages(
        self,
        snapshot: RolloutReadSnapshot,
        message_sequence: int,
        *,
        chain: ContextChain | None = None,
    ) -> list[BaseMessage]:
        """显式 full 模式，返回 LangGraph 可执行的完整消息列表。"""
        resolved_chain = chain or self.resolve_chain(snapshot, message_sequence)
        return self._storage.checkpoints.materialize_messages(
            snapshot.session_id,
            snapshot.thread_id,
            snapshot.checkpoint_ns,
            message_sequence,
            snapshot=snapshot,
            context_ranges=resolved_chain.ranges,
        )

    def read_canonical_items(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        item_ids: Iterable[str] | None = None,
        max_item_bytes: int | None = None,
    ) -> list[CanonicalItemRecord]:
        """按已提交 catalog 读取 canonical item，不扫描 JSONL 头部。"""
        return self._storage.storage.read_items(
            snapshot.session_id,
            snapshot.thread_id,
            checkpoint_ns=snapshot.checkpoint_ns,
            item_ids=item_ids,
            snapshot=snapshot, max_item_bytes=max_item_bytes,
        )

    def read_result_attempt(
        self, snapshot: RolloutReadSnapshot, chain: ContextChain, result: CanonicalItemRecord,
    ) -> CanonicalItemRecord:
        """历史行可能引用图消息。只关联同一可见范围内、正文一致的实际工具结果。"""
        if result.producer_ref["producer_kind"] != "provider":
            return result
        row = _select_existing_tool_result(snapshot.connection, result, attempt_only=True)
        if row is None or self.inspect_item_metadata(snapshot, chain, item_id=row[0], message_id=None) is None:
            return result
        attempt, = self.read_canonical_items(snapshot, item_ids=[row[0]], max_item_bytes=8 * 1024**2)
        if attempt.producer_ref["producer_kind"] != "tool" or not _same_tool_result_payload(attempt, result):
            raise ValueError("工具结果与实际执行记录不一致")
        return attempt

    def read_available_items(
        self, snapshot: RolloutReadSnapshot, *, item_ids: Iterable[str],
    ) -> AvailableItems:
        """按本次视图已授权的选集读取，保留不可用成员的身份和原因。"""
        return self._storage.storage.read_available_items(
            snapshot.session_id, snapshot.thread_id, checkpoint_ns=snapshot.checkpoint_ns,
            item_ids=item_ids, snapshot=snapshot,
        )

    def read_context_items(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        chain: ContextChain,
    ) -> list[CanonicalItemRecord]:
        """按 context view 的 logical item ordinal 读取已提交 item。"""
        return self._storage.checkpoints.read_items_for_view(snapshot, self.context_view_id(chain))

    def read_message_search_candidates(
        self, snapshot: RolloutReadSnapshot, view_id: str, *,
        lower_ordinal: int, limit: int, deadline: float, item_id: str | None = None,
        category: Literal["message", "tool_result"] = "message",
        upper_ordinal: int | None = None, reverse: bool = False, scopes: Sequence[str] = (),
        frozen_segment: SharedForkSegment | None = None,
    ) -> list[tuple[int, str, str, int]]:
        return message_search_candidates(
            snapshot.connection, view_id,
            lower_ordinal=lower_ordinal, limit=limit, deadline=deadline, item_id=item_id,
            category=category, upper_ordinal=upper_ordinal, reverse=reverse, scopes=scopes,
            context_cutoff=frozen_segment.context_cutoff if frozen_segment else None,
            commit_cutoff=frozen_segment.commit_cutoff if frozen_segment else None,
        )

    def read_message_search_anchor(
        self, snapshot: RolloutReadSnapshot, view_id: str, *,
        item_id: str | None, turn_id: str | None, frozen_segment: SharedForkSegment | None = None,
    ) -> int | None:
        return message_search_anchor_ordinal(
            snapshot.connection, view_id,
            item_id=item_id, turn_id=turn_id,
            context_cutoff=frozen_segment.context_cutoff if frozen_segment else None,
            commit_cutoff=frozen_segment.commit_cutoff if frozen_segment else None,
        )

    def inspect_item_metadata(self, snapshot: RolloutReadSnapshot, chain: ContextChain, *,
                              item_id: str | None, message_id: str | None) -> ItemInspectionMetadata | None:
        return inspect_item_metadata(snapshot.connection,
            self.context_view_id(chain), item_id=item_id, message_id=message_id,
            frozen_segment=chain.frozen_segment)

    def shared_fork_segments(self, session_id: str, thread_id: str) -> tuple[SharedForkSegment, ...]:
        return self._storage.storage.fork_history_segments(session_id, thread_id)

    def frozen_missing_tool_calls(
        self, snapshot: RolloutReadSnapshot, item_ids: Sequence[str],
    ) -> frozenset[str]:
        if not item_ids:
            return frozenset()
        inherited = self.shared_fork_segments(snapshot.session_id, snapshot.thread_id)
        return frozen_missing_tool_item_ids(snapshot.connection, item_ids) | frozenset(item_ids).intersection(
            item_id for segment in inherited for item_id in segment.missing_tool_item_ids
        )

    @contextmanager
    def open_frozen_segment(
        self, session_id: str, segment: SharedForkSegment,
    ) -> Iterator[tuple[RolloutReadSnapshot, ContextChain]]:
        with self._storage.storage.open_frozen_fork_snapshot(session_id, segment) as (source, head):
            yield source, ContextChain(head, ((segment.view_id, 0, head),), frozen_segment=segment)

    @contextmanager
    def open_inherited_history_item(
        self, session_id: str, thread_id: str, *, item_id: str | None, message_id: str | None,
        resolve_request: bool = False,
    ) -> Iterator[tuple[RolloutReadSnapshot, ItemInspectionMetadata] | None]:
        """只按发布的冻结段定位，命中后把同一物理快照借给正文读取。"""
        for segment in reversed(self.shared_fork_segments(session_id, thread_id)):
            with self.open_frozen_segment(session_id, segment) as (source, chain):
                row = self.inspect_item_metadata(source, chain, item_id=item_id, message_id=message_id)
                if row is not None:
                    if (resolve_request and row.model_call_id is None and row.execution_id is not None
                            and row.semantic_kind in {"user_input", "task_input"}):
                        call_id = first_frozen_execution_call(source.connection, segment, row.execution_id)
                        row = row._replace(model_call_id=call_id)
                    yield source, row
                    return
        yield None

    def read_tool_result_metadata(
        self, snapshot: RolloutReadSnapshot, chain: ContextChain, *, after: int,
        limit: int, deadline: float, item_id: str | None = None,
    ) -> list[tuple[int, str, str, str, str | None, str, str]]:
        segment = chain.frozen_segment
        return tool_result_metadata(snapshot.connection,
            self.context_view_id(chain), after=after, limit=limit, deadline=deadline, item_id=item_id,
            context_cutoff=segment.context_cutoff if segment else None, commit_cutoff=segment.commit_cutoff if segment else None)

    def resolve_turn_anchor(
        self,
        snapshot: RolloutReadSnapshot,
        turn_id: str,
        *,
        anchor_mode: str = "inclusive",
        require_completed: bool = False,
    ) -> RolloutTurnAnchor:
        return self._storage.checkpoints.resolve_turn_anchor(
            snapshot,
            turn_id,
            anchor_mode=anchor_mode,
            require_completed=require_completed,
        )

    def resolve_latest_completed_turn_anchor(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        anchor_mode: str = "inclusive",
    ) -> RolloutTurnAnchor | None:
        return self._storage.checkpoints.resolve_latest_completed_turn_anchor(
            snapshot,
            anchor_mode=anchor_mode,
        )

    def read_turn_anchor_messages(
        self,
        snapshot: RolloutReadSnapshot,
        anchor: RolloutTurnAnchor,
    ) -> list[BaseMessage]:
        connection = snapshot.connection
        sequences = self._storage.storage._view_message_sequences_from_connection(
            connection, anchor.view_id, prefix=anchor.prefix,
        )
        values = self._storage.checkpoints._read_messages(
            snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns,
            sequences,
            connection=connection,
        )
        return [self._storage.storage._codec().from_dict(value) for value in values]

    def read_projection_records(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        chain: ContextChain,
        after_sequence: int = 0,
        through_sequence: int | None = None,
        branch_id: str | None = None,
        turn_id: str | None = None,
        kinds: Iterable[str] | None = None,
    ) -> list[dict[str, object]]:
        """projection/detail 模式的有限 offset 记录读取。"""
        return self._storage.checkpoints.read_indexed_records(
            snapshot.session_id,
            snapshot.thread_id,
            snapshot.checkpoint_ns,
            after_sequence=after_sequence,
            through_sequence=through_sequence,
            sequence_ranges=chain.ranges,
            branch_id=branch_id,
            turn_id=turn_id,
            kinds=kinds,
            snapshot=snapshot,
        )

    def read_existing_turn_ids(
        self, snapshot: RolloutReadSnapshot, turn_ids: Iterable[str]
    ) -> set[str]:
        return self._storage.storage.read_existing_turn_ids(snapshot, turn_ids)

    def read_turn_projections(
        self,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
        turn_ids: Iterable[str], *, activity_before: int | None = None,
        activity_after: int | None = None, activity_around: int | None = None,
        activity_limit: int | None = None, item_ids: tuple[str, ...] | None = None,
        tool_call_ids: frozenset[str] | None = None,
        outline: bool = False, include: frozenset[str] | None = None,
        queued_turn_ids: frozenset[str] = frozenset(),
    ) -> dict[str, dict[str, object]]:
        return self._storage.storage.read_turn_projections(
            snapshot, self.context_view_id(chain), turn_ids, activity_before=activity_before,
            activity_after=activity_after, activity_around=activity_around,
            activity_limit=activity_limit, item_ids=item_ids, tool_call_ids=tool_call_ids, outline=outline, include=include,
            queued_turn_ids=queued_turn_ids, frozen_segment=chain.frozen_segment,
        )

    def read_projection_records_batch(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        turn_ids: Iterable[str],
        chain: ContextChain,
        kinds: Iterable[str] = ("message_append",),
        message_roles: Iterable[str] | None = None,
        tool_kinds: Iterable[str] | None = None,
        tool_call_ids: Iterable[str] | None = None,
        required_sequences: Mapping[str, Iterable[int]] | None = None,
        queued_roots: Mapping[str, int] | None = None,
        history_gaps: dict[str, list[ItemReadGap]] | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        return self._storage.checkpoints.read_indexed_records_batch(
            snapshot,
            turn_ids=turn_ids,
            sequence_ranges=chain.ranges,
            kinds=kinds,
            message_roles=message_roles,
            tool_kinds=tool_kinds,
            tool_call_ids=tool_call_ids,
            required_sequences=required_sequences,
            queued_roots=queued_roots, history_gaps=history_gaps,
            context_cutoff=chain.frozen_segment.context_cutoff if chain.frozen_segment else None,
            commit_cutoff=chain.frozen_segment.commit_cutoff if chain.frozen_segment else None,
        )

    def read_turn_spans(
        self,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
    ) -> list[tuple[str, int, int]]:
        return self._storage.checkpoints.indexed_turn_spans_for_ranges(snapshot, chain.ranges)

    def context_view_id(self, chain: ContextChain) -> str:
        if not chain.ranges:
            raise RuntimeError("context view 链为空")
        return chain.ranges[-1][0]

    def read_item_position(self, snapshot: RolloutReadSnapshot, chain: ContextChain, item_id: str) -> tuple[int, str | None]:
        segment = chain.frozen_segment
        return self._storage.storage.read_item_position(
            snapshot, self.context_view_id(chain), item_id,
            context_cutoff=segment.context_cutoff if segment else None,
            commit_cutoff=segment.commit_cutoff if segment else None,
        )

    def read_history_snapshot_bounds(
        self,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
    ) -> HistorySnapshotBounds:
        """读取本 snapshot/view 的冻结 history revision 与分页上界。"""
        return self._storage.storage.read_history_snapshot_bounds(
            snapshot,
            self.context_view_id(chain),
            context_cutoff=chain.frozen_segment.context_cutoff if chain.frozen_segment else None,
            commit_cutoff=chain.frozen_segment.commit_cutoff if chain.frozen_segment else None,
        )

    def read_context_turn_page(
        self,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
        *,
        direction: str,
        anchor_ordinal: int | None,
        upper_ordinal: int | None,
        limit: int,
    ) -> tuple[list[tuple[str, int, int, int, int]], bool]:
        return self._storage.storage.read_context_turn_page(
            snapshot,
            self.context_view_id(chain),
            direction=direction,
            anchor_ordinal=anchor_ordinal,
            upper_ordinal=upper_ordinal,
            limit=limit, context_cutoff=chain.frozen_segment.context_cutoff if chain.frozen_segment else None,
            commit_cutoff=chain.frozen_segment.commit_cutoff if chain.frozen_segment else None,
        )

    def read_context_turn_ids(
        self,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
        turn_ids: Iterable[str],
    ) -> list[tuple[str, int, int, int, int]]:
        return self._storage.storage.read_context_turn_ids(
            snapshot,
            self.context_view_id(chain),
            turn_ids, context_cutoff=chain.frozen_segment.context_cutoff if chain.frozen_segment else None,
            commit_cutoff=chain.frozen_segment.commit_cutoff if chain.frozen_segment else None,
        )

    def read_queued_turn_roots(
        self, snapshot: RolloutReadSnapshot, turn_ids: Iterable[str],
    ) -> list[tuple[str, int, int]]:
        return self._storage.storage.read_queued_turn_roots(snapshot, turn_ids)

    def resolve_context_turn_item_window(
        self,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
        *,
        first_logical_turn_ordinal: int,
        last_logical_turn_ordinal: int,
    ) -> ContextTurnItemWindow:
        """在本 snapshot 中解析 Turn window 对应的 membership ordinal bounds。"""
        return self._storage.storage.resolve_context_turn_item_window(
            snapshot,
            self.context_view_id(chain),
            first_logical_turn_ordinal=first_logical_turn_ordinal,
            last_logical_turn_ordinal=last_logical_turn_ordinal,
        )

    def read_internal_execution_history_page(
        self,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
        *,
        direction: str,
        anchor_logical_item_ordinal: int | None,
        lower_logical_item_ordinal: int | None,
        upper_logical_item_ordinal: int | None,
        snapshot_upper_logical_item_ordinal: int | None,
        limit: int,
        execution_id: str | None = None,
        item_ids: tuple[str, ...] | None = None,
        outline: bool = False,
    ) -> InternalExecutionHistoryPage:
        """同一 view/snapshot 在 SQL 中择一，再读取有界元数据与正文页。"""
        return self._storage.storage.read_internal_execution_history_page(
            snapshot,
            self.context_view_id(chain),
            direction=direction,
            anchor_logical_item_ordinal=anchor_logical_item_ordinal,
            lower_logical_item_ordinal=lower_logical_item_ordinal,
            upper_logical_item_ordinal=upper_logical_item_ordinal,
            snapshot_upper_logical_item_ordinal=snapshot_upper_logical_item_ordinal,
            limit=limit,
            execution_id=execution_id,
            item_ids=item_ids, outline=outline,
        )

    def decode_message(
        self,
        value: object,
        *,
        summary_only: bool = False,
    ) -> BaseMessage:
        return self._storage.checkpoints.decode_indexed_message(
            value,
            summary_only=summary_only,
        )
