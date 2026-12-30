"""按已提交 snapshot 查询 rollout 历史，展示转换由 mapping 层负责。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack, nullcontext
from time import monotonic

from langchain_core.messages import BaseMessage, HumanMessage

from app.core.exceptions import NotFoundError
from app.core.history_loading import (
    DEFAULT_INITIAL_INCLUDE,
    HistoryLoadingConfig,
    default_history_loading_config,
)
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import matches_tool_call_id
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidencePage,
    HistoryEvidenceRequest,
)
from app.schemas.internal_v2.message_stream import TranscriptHistoryVersionDTO
from app.schemas.internal_v2.turn import (
    ContextNoticeAnchorDTO,
    ContextNoticeBatchDTO,
    InternalExecutionHistoryDTO,
    TranscriptContextNoticesDTO,
    TurnDetailDTO,
    TurnHistoryGapDTO,
    TurnHistoryInclude,
    TurnHistoryLoadRequest,
    TurnHistoryPageDTO,
    TurnResponseItemDTO,
    TurnSummaryDTO,
)
from app.schemas.internal_v2.turn_search import (
    ThreadItemContentDTO,
    ThreadItemInspectionDTO,
    ThreadItemInspectionRequest,
    ThreadItemLocationDTO,
    ThreadToolResultListDTO,
    TurnMessageSearchRequest,
    TurnMessageSearchResultsDTO,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    project_annotations,
)
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    ContextChain,
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    InternalExecutionHistoryEntry,
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import strict_text
from app.services.infrastructure.rollout_history.context_notices import (
    decode_context_cursor,
    read_notice_parts,
)
from app.services.infrastructure.rollout_history.errors import (
    HistoryItemUnavailableError,
    InvalidTurnCursorError,
    StaleTurnCursorError,
    StaleTurnReferenceError,
)
from app.services.infrastructure.rollout_history.evidence import (
    check_evidence_boundary,
    missing_evidence,
    read_evidence,
)
from app.services.infrastructure.rollout_history.message_search import (
    MessageSearchBudget,
    search_messages,
    verify_message_reference,
)
from app.services.infrastructure.rollout_history.paging import (
    HistoryPageReadMixin,
)
from app.services.infrastructure.rollout_history.snapshot import (
    HistoryReadView,
    IndexedHistorySnapshots,
    IndexedTurnSpan,
)
from app.services.infrastructure.rollout_history.tool_result import (
    ToolOutputChangedError,
    read_program_evidence,
    read_tool_result_output,
)
from app.services.infrastructure.tool_output_store import ToolOutputStore
from app.services.mapping.itemized.history_turns.content import is_internal
from app.services.mapping.itemized.history_turns.detail import build_detail
from app.services.mapping.itemized.history_turns.internal_execution import (
    build_internal_execution_history,
)
from app.services.mapping.itemized.history_turns.item_content import item_contents
from app.services.mapping.itemized.history_turns.projection import (
    HistoryProjectionBudget,
    project_detail,
    summary,
    visible_input,
)
from app.services.mapping.itemized.history_turns.tools import tool_result_metadata_dto
from app.services.mapping.turn_response_items import (
    enrich_selected_items,
    response_items_from_records,
)

_ASSISTANT_HISTORY_FIELDS = frozenset(
    {"assistant", "assistant_text", "text", "reasoning_detail"}
)


class RolloutHistoryReader(HistoryPageReadMixin):
    def __init__(self, context_reader: RolloutContextReader, *, tool_outputs: ToolOutputStore | None = None) -> None:
        self._context_reader = context_reader
        self._tool_outputs = tool_outputs
        self._snapshots = IndexedHistorySnapshots(context_reader)

    def read_evidence(self, session_id: str, thread_id: str, request: HistoryEvidenceRequest) -> HistoryEvidencePage:
        if request.mode == "program_calls":
            with self._snapshots.view(session_id, thread_id) as view:
                return read_program_evidence(view, session_id, request, self._tool_outputs)
        indexed = self._snapshots.read(session_id, thread_id)
        with indexed.snapshot if indexed is not None else nullcontext():
            return read_evidence(self._context_reader, indexed, request, session_id=session_id, thread_id=thread_id)

    def check_evidence_boundary(self, session_id: str, thread_id: str, boundary: str) -> None:
        indexed = self._snapshots.read(session_id, thread_id)
        with indexed.snapshot if indexed is not None else nullcontext():
            check_evidence_boundary(
                indexed, boundary, workspace_id=self._context_reader.workspace_id,
                session_id=session_id, thread_id=thread_id,
            )

    def missing_evidence(
        self, session_id: str, thread_id: str, refs: tuple[tuple[str, str], ...],
    ) -> tuple[tuple[str, str], ...]:
        indexed = self._snapshots.read(session_id, thread_id)
        if indexed is None:
            return refs
        with indexed.snapshot:
            return missing_evidence(indexed, refs)

    def transcript_version(self, session_id: str, thread_id: str) -> TranscriptHistoryVersionDTO:
        """只读原事务的版本，不加载视图链、Turn 或正文。"""
        try:
            with self._context_reader.open_snapshot(session_id, thread_id) as snapshot:
                return TranscriptHistoryVersionDTO(
                    projection_epoch=snapshot.projection_epoch,
                    history_view_revision=snapshot.manifest.history_view_revision,
                )
        except RolloutNotMaterializedError:
            return TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)

    def transcript_context_notices(
        self, session_id: str, thread_id: str, *, execution_id: str,
        turn_id: str, turn_stream_id: str, event_seq: int, model_call_id: str, recovery: bool,
    ) -> TranscriptContextNoticesDTO | None:
        """按已派发的模型调用投影元数据；快照仅回补同执行截至该调用的标记。"""
        indexed = self._snapshots.read(session_id, thread_id)
        if indexed is None:
            return None
        with indexed.snapshot as snapshot:
            groups = read_notice_parts(
                self._context_reader, snapshot, indexed.chain, turn_ids=[], execution_ids=[execution_id],
                model_call_id=None if recovery else model_call_id, through_model_call_id=model_call_id,
            )
        items = groups.get(turn_id)
        if not items:
            return None
        self._place_response_items(items, self._snapshots.inherited_item_offset(session_id, thread_id))
        return TranscriptContextNoticesDTO(
            turn_id=turn_id, turn_stream_id=turn_stream_id, event_seq=event_seq,
            projection_epoch=indexed.projection_epoch, items=items,
        )

    def search_messages(
        self, session_id: str, thread_id: str, request: TurnMessageSearchRequest,
        *, budget: MessageSearchBudget | None = None,
    ) -> TurnMessageSearchResultsDTO:
        indexed = self._snapshots.read(session_id, thread_id)
        with indexed.snapshot if indexed is not None else nullcontext():
            inherited = self._context_reader.shared_fork_segments(session_id, thread_id)
            if indexed is None and not inherited and request.cursor is not None:
                raise InvalidTurnCursorError("尚未物化的历史不能使用搜索 cursor")
            return search_messages(
                self._context_reader, session_id, thread_id, indexed, request, inherited=inherited,
                budget=budget, tool_outputs=self._tool_outputs,
            )

    def inspect_item(
        self, session_id: str, thread_id: str, request: ThreadItemInspectionRequest,
    ) -> tuple[ThreadItemInspectionDTO, str]:
        """同时返回同 Session 内 Trace 或请求日志的读取归属。"""
        with ExitStack() as scope:
            indexed = self._snapshots.read(session_id, thread_id)
            row = None
            if indexed is not None:
                snapshot = scope.enter_context(indexed.snapshot)
                if indexed.view_id is not None:
                    row = self._context_reader.inspect_item_metadata(snapshot, indexed.chain,
                        item_id=request.item_id, message_id=request.message_id)
            inherited = row is None
            if row is None:
                scope.close()
                hit = scope.enter_context(self._context_reader.open_inherited_history_item(
                    session_id, thread_id, item_id=request.item_id, message_id=request.message_id,
                    resolve_request=request.operation == "request",
                ))
                if hit is None:
                    raise NotFoundError("Item 不存在或已不在当前 Thread 的可见历史中")
                snapshot, row = hit
            location = ThreadItemLocationDTO.model_validate(row, from_attributes=True)
            if inherited and request.operation == "request" and location.model_call_id is None:
                raise NotFoundError("此继承 Item 没有可核验的冻结模型请求来源")
            result = ThreadItemInspectionDTO(location=location)
            if request.operation in {"content_metadata", "content", "raw_content", "input_text"}:
                if location.byte_length > 8 * 1024 * 1024:
                    raise ValueError("单个 Item 超过 8 MiB 内容读取上限，请打开其原始资源")
                item, = self._context_reader.read_canonical_items(
                    snapshot, item_ids=[location.item_id], max_item_bytes=8 * 1024 * 1024,
                )
                if request.operation == "input_text":
                    _, text = visible_input(item, project_annotations(item))
                    if not text:
                        raise NotFoundError("此轮没有可复制的输入文本")
                    result.contents = [ThreadItemContentDTO(name="input", language="plaintext", content=text, encoding="utf-8")]
                    return result, thread_id
                output = read_tool_result_output(
                    item, self._tool_outputs, 8 * 1024 * 1024 - location.byte_length,
                    snapshot=snapshot,
                ) if item.semantic_kind == "tool_result" else None
                if output is not None and output[0] is None:
                    raise ValueError("此工具结果超过 8 MiB 内容读取上限，请打开其原始输出资源")
                result.contents = item_contents(item, tool_output=output[0] if output is not None else None,
                    preserve_text=request.operation == "raw_content")
                if request.operation == "content_metadata":
                    # 格式沿同一 canonical 投影推导；选择打开方式不向客户端预传正文。
                    result.contents = [content.model_copy(update={"content": None}) for content in result.contents]
            if request.operation == "request" and row.request_log_thread_id is not None:
                return result, row.request_log_thread_id
            return result, snapshot.thread_id

    def list_tool_results(
        self,
        session_id: str,
        thread_id: str,
        *,
        after: int = 0,
        limit: int = 100,
        view_id: str | None = None,
        view_revision: int | None = None,
    ) -> ThreadToolResultListDTO:
        with self._snapshots.view(session_id, thread_id) as view:
            if view_id is not None and view.view_id is None:
                raise InvalidTurnCursorError("当前 Thread 没有可续查的历史视图")
            if view_id is not None and (
                view.view_id != view_id or view.revision != view_revision
            ):
                raise StaleTurnCursorError(
                    session_id=session_id,
                    cursor_epoch=view.projection_epoch,
                    current_epoch=view.projection_epoch,
                    cursor_history_view_revision=view_revision,
                    current_history_view_revision=view.revision,
                )
            deadline = monotonic() + 1.0
            rows = []
            for part in view.slices:
                upper = part.bounds.upper_logical_item_ordinal
                if upper is None or upper + part.item_offset <= after:
                    continue
                history = part.history
                results = self._context_reader.read_tool_result_metadata(
                    history.snapshot,
                    history.chain,
                    after=max(-1, after - part.item_offset),
                    limit=limit + 1 - len(rows),
                    deadline=deadline,
                )
                rows.extend(
                    (ordinal + part.item_offset, *fields)
                    for ordinal, *fields in results
                )
                if len(rows) > limit:
                    break
            return ThreadToolResultListDTO(
                session_id=session_id,
                thread_id=thread_id,
                items=[tool_result_metadata_dto(row) for row in rows[:limit]],
                next_after=rows[limit - 1][0] if len(rows) > limit else None,
                source_view_id=view.view_id,
                source_view_revision=view.revision,
            )

    def bootstrap(
        self,
        session_id: str,
        thread_id: str,
        *,
        policy: HistoryLoadingConfig | None = None,
    ) -> tuple[TurnSummaryDTO | None, str | None, int]:
        with self._snapshots.view(session_id, thread_id) as view:
            if view.view_id is None or view.upper_turn is None:
                return None, None, view.projection_epoch
            configured = policy or default_history_loading_config()
            request = TurnHistoryLoadRequest(direction="tail", turns=1)
            # 启动只需要最新 Turn；独立执行随普通历史页读取。
            rows, _ = view.turn_page(
                direction="tail",
                anchor_ordinal=None,
                upper_ordinal=view.upper_turn,
                limit=1,
            )
            span = self._span_from_row(rows[0])
            page = self._project_page(
                session_id,
                view,
                [span],
                include=configured.initial_include,
                next_cursor=None,
                has_more=False,
                projection_epoch=view.projection_epoch,
            )
            binding = self._cursor_binding(
                request,
                configured,
                None,
                history_view_revision=view.revision,
                turn_read_upper_bound=view.upper_turn,
                logical_item_read_upper_bound=view.upper_item,
            )
            cursor = self._indexed_before_cursor(
                session_id,
                view,
                binding=binding,
                stage=0,
                turn_ordinal=span.ordinal,
                logical_item_ordinal=None,
            )
            return page.summaries[0], cursor, view.projection_epoch

    def load(
        self,
        session_id: str,
        thread_id: str,
        request: TurnHistoryLoadRequest,
        *,
        policy: HistoryLoadingConfig | None = None,
    ) -> TurnHistoryPageDTO:
        with self._snapshots.view(session_id, thread_id) as view:
            if view.local is None and not view.shared:
                item_id = request.anchor_item_id or (request.item_ids or [None])[0]
                if item_id is not None:
                    raise HistoryItemUnavailableError(
                        session_id=session_id, thread_id=thread_id, item_id=item_id
                    )
                if request.context_cursor is not None or request.cursor is not None:
                    raise InvalidTurnCursorError("尚未物化的历史不能使用游标")
                binding = self._cursor_binding(
                    request,
                    policy or default_history_loading_config(),
                    None,
                    history_view_revision=0,
                    turn_read_upper_bound=None,
                    logical_item_read_upper_bound=None,
                )
                references = request.turn_ids or (
                    [binding.anchor_turn_id]
                    if binding.anchor_turn_id is not None
                    else []
                )
                if references:
                    raise StaleTurnReferenceError(
                        session_id=session_id, turn_ids=references
                    )
                return TurnHistoryPageDTO(
                    items=[], projection_epoch=view.projection_epoch
                )

            committed_revision = request.committed_item_revision
            source_revision = request.source_view_revision
            if (committed_revision is not None and view.revision < committed_revision
                or source_revision is not None and view.revision != source_revision):
                raise StaleTurnCursorError(
                    session_id=session_id,
                    cursor_epoch=view.projection_epoch,
                    current_epoch=view.projection_epoch,
                    cursor_history_view_revision=source_revision if source_revision is not None else committed_revision,
                    current_history_view_revision=view.revision,
                )
            if request.source_view_id is not None and request.source_view_id != view.view_id:
                raise InvalidTurnCursorError("详情来源不属于当前 context view")
            located_item = None
            located_item_position = None
            for item_id in (
                [request.anchor_item_id]
                if request.anchor_item_id
                else request.item_ids or []
            ):
                hit = view.find_item(item_id)
                if hit is None:
                    raise HistoryItemUnavailableError(
                        session_id=session_id, thread_id=thread_id, item_id=item_id
                    )
                part, row = hit
                location = ThreadItemLocationDTO.model_validate(row, from_attributes=True)
                if request.item_ids is not None and (
                    location.turn_id
                    != (request.turn_ids[0] if request.turn_ids else None)
                    or request.execution_id is not None
                    and location.execution_id != request.execution_id
                ):
                    raise InvalidTurnCursorError("所选 Item 不属于请求过程")
                if request.anchor_item_id:
                    if "activity_outline" in (request.include or ()) and (
                        request.turn_ids is not None and location.turn_id != request.turn_ids[0]
                        or request.execution_id is not None and location.execution_id != request.execution_id
                    ):
                        raise InvalidTurnCursorError("所定位 Item 不属于请求过程")
                    located_item = location
                    located_item_position = view.item_position(part, item_id)
            if request.context_cursor is not None:
                cursor = decode_context_cursor(request.context_cursor, session_id, view)
                part = view.slices[cursor.segment or 0]
                history = part.history
                notices = read_notice_parts(
                    self._context_reader,
                    history.snapshot,
                    history.chain,
                    turn_ids=cursor.turn_ids,
                    execution_ids=cursor.execution_ids,
                    cursor=cursor,
                    target=view if view.shared else None,
                    segment=cursor.segment,
                )
                for parts in notices.values():
                    self._place_response_items(parts, part.item_offset)
                return TurnHistoryPageDTO(
                    items=[],
                    projection_epoch=view.projection_epoch,
                    source_view_id=view.view_id,
                    source_view_revision=view.revision,
                    context_notices=[
                        ContextNoticeBatchDTO(
                            owner_id=owner,
                            owner_kind="turn"
                            if owner in cursor.turn_ids
                            else "execution",
                            items=parts,
                        )
                        for owner, parts in notices.items()
                    ],
                )
            located = None
            located_tool = None
            if (
                request.anchor_message is not None
                or request.anchor_tool_result is not None
            ):
                item_id = (
                    request.anchor_message.item_id
                    if request.anchor_message
                    else request.anchor_tool_result
                )
                hit = view.find_item(item_id)
                if hit is None:
                    raise StaleTurnReferenceError(
                        session_id=session_id, turn_ids=[request.anchor_turn_id]
                    )
                part, _row = hit
                history = part.history
                if request.anchor_message is not None:
                    located = verify_message_reference(
                        self._context_reader,
                        history,
                        request.anchor_turn_id,
                        request.anchor_message,
                        tool_outputs=self._tool_outputs,
                    )
                else:
                    rows = self._context_reader.read_tool_result_metadata(
                        history.snapshot,
                        history.chain,
                        after=0,
                        limit=1,
                        deadline=monotonic() + 1.0,
                        item_id=request.anchor_tool_result,
                    )
                    if not rows or rows[0][2] != request.anchor_turn_id:
                        raise StaleTurnReferenceError(
                            session_id=session_id, turn_ids=[request.anchor_turn_id]
                        )
                    located_tool = tool_result_metadata_dto(rows[0])
            page = self._load_indexed_history(
                session_id,
                request,
                view,
                policy=policy,
                located_tool_call_id=located.tool_call_id
                if located is not None
                else located_tool.tool_call_id
                if located_tool
                else None,
                located_item_position=located_item_position,
            )
            return page.model_copy(
                update={
                    "located_message": located,
                    "located_tool_result": located_tool,
                    "located_item": located_item,
                }
            )

    def _load_indexed_span(
        self,
        session_id: str,
        span: IndexedTurnSpan,
        *,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
        records: list[dict[str, object]],
        projection: dict[str, object] | None = None,
        load_tool_payload: bool = False,
        include: tuple[str, ...] | None = None,
        tool_call_ids: frozenset[str] | None = None,
    ) -> TurnDetailDTO:
        if projection is None:
            raise RuntimeError(f"历史 Turn 缺少 canonical projection: {span.turn_id}")
        job_id = strict_text(
            projection.get("job_id"), field=f"turn_projection.job_id:{span.turn_id}"
        )
        selected_records = records
        messages: list[BaseMessage] = []
        message_sequences: list[int] = []
        fields = set(include or ())
        final_sequence = (
            projection.get("final_message_sequence") if projection is not None else None
        )
        selective = projection is not None and include is not None
        for record in selected_records:
            serialized_message = record.get("message")
            message_type = self._serialized_message_type(record)
            is_tool = message_type == "tool"
            if selective and not self._should_materialize_message(
                record,
                message_type=message_type,
                final_sequence=final_sequence,
                fields=fields,
                load_tool_payload=load_tool_payload,
            ):
                continue
            messages.append(
                self._context_reader.decode_message(
                    serialized_message,
                    summary_only=is_tool and not load_tool_payload,
                )
            )
            message_sequence = record.get("_indexed_sequence")
            if not isinstance(message_sequence, int) or isinstance(
                message_sequence, bool
            ):
                raise TypeError("rollout message 缺少有效 message_sequence")
            message_sequences.append(message_sequence)
        projection_mode = (
            "detail"
            if fields
            & {
                "text",
                "reasoning_detail",
                "tool_call",
                "tool_result",
                "assistant",
                "assistant_text",
                "thinking",
            }
            else "summary"
        )
        for message in messages:
            if (isinstance(message, HumanMessage) and not is_internal(message)
                    and message.id != projection["root_message_id"] and message.id not in projection["user_supplements"]):
                raise RuntimeError(f"Turn 非根用户输入缺少可见 Item 坐标: {span.turn_id}/{message.id}")
        response_items = response_items_from_records(
            selected_records,
            projection=projection,
            mode=projection_mode,
            include=frozenset(fields),
            tool_call_ids=tool_call_ids,
        )
        detail = build_detail(
            session_id,
            span.ordinal,
            messages,
            turn_id=span.turn_id,
            thread_id=snapshot.thread_id,
            job_id=job_id,
            root_logical_item_ordinal=span.root_logical_item_ordinal,
            source_view_id=self._context_reader.context_view_id(chain),
            source_view_revision=snapshot.manifest.history_view_revision,
            message_sequences=message_sequences,
            projection=projection,
            response_items=response_items,
            tool_call_ids=tool_call_ids,
            include_final=bool(fields & {"final_response", "assistant"}),
        )
        detail.history_gaps = [
            TurnHistoryGapDTO(item_id=gap.item_id, logical_item_ordinal=ordinal, reason=gap.reason)
            for ordinal, gap in projection.get("history_gaps", {}).values()
        ]
        return detail

    @staticmethod
    def _serialized_message_type(record: Mapping[str, object]) -> str | None:
        message = record.get("message")
        if isinstance(message, Mapping):
            value = message.get("type")
            if isinstance(value, str):
                return value
        return None

    @staticmethod
    def _serialized_message_has_tool_calls(record: Mapping[str, object]) -> bool:
        message = record.get("message")
        if isinstance(message, Mapping):
            data = message.get("data")
            if isinstance(data, Mapping) and isinstance(data.get("tool_calls"), list):
                return bool(data["tool_calls"])
        return False

    @classmethod
    def _should_materialize_message(
        cls,
        record: Mapping[str, object],
        *,
        message_type: str | None,
        final_sequence: object,
        fields: set[str],
        load_tool_payload: bool,
    ) -> bool:
        sequence = record.get("_indexed_sequence")
        is_final = (
            isinstance(sequence, int)
            and not isinstance(sequence, bool)
            and isinstance(final_sequence, int)
            and not isinstance(final_sequence, bool)
            and sequence == final_sequence
        )
        final_pointer_available = isinstance(final_sequence, int) and not isinstance(
            final_sequence, bool
        )
        if message_type == "human":
            return bool(fields & {"user", "internal"})
        if message_type == "tool":
            return load_tool_payload
        if message_type == "ai":
            return (
                not final_pointer_available
                or is_final
                or "assistant" in fields
                or "assistant_text" in fields
                or "text" in fields
                or "reasoning_detail" in fields
                or (
                    load_tool_payload and cls._serialized_message_has_tool_calls(record)
                )
            )
        return "internal" in fields

    def _project_slice(
        self,
        session_id: str,
        spans: list[IndexedTurnSpan],
        *,
        include: tuple[str, ...],
        budget: HistoryProjectionBudget,
        summary_budget: HistoryProjectionBudget,
        snapshot: RolloutReadSnapshot,
        chain: ContextChain,
        tool_call_ids: tuple[str, ...] = (),
        internal_entries: tuple[InternalExecutionHistoryEntry, ...] = (),
        activity_limit: int | None = None,
        item_ids: tuple[str, ...] | None = None,
        projections: dict[str, dict[str, object]] | None = None,
        anchor_context: ContextNoticeAnchorDTO | None = None,
        context_turn_id: str | None = None,
        target: HistoryReadView | None = None,
        segment: int | None = None,
    ) -> tuple[list[TurnDetailDTO], list[TurnSummaryDTO], list[InternalExecutionHistoryDTO]]:
        include_fields = set(include)
        input_preview = "input_preview" in include_fields
        load_tool_payload = (
            "tool_call" in include_fields or "tool_result" in include_fields
        )
        selected_tool_call_ids = frozenset(tool_call_ids) or None
        queued_roots = {span.turn_id: span.first_sequence for span in spans if span.root_logical_item_ordinal is None}
        projections = projections if projections is not None else self._context_reader.read_turn_projections(
            snapshot,
            chain,
            [span.turn_id for span in spans],
            activity_limit=activity_limit, item_ids=item_ids, outline="activity_outline" in include, include=frozenset(include),
            queued_turn_ids=frozenset(queued_roots), tool_call_ids=selected_tool_call_ids,
        )
        if input_preview:
            root_ids = [projections[span.turn_id]["root_input_item_id"] for span in spans]
            available = self._context_reader.read_available_items(
                snapshot, item_ids=[root for root in root_ids if root is not None],
            )
            roots = {item.item_id: item for item in available.items}
            gaps = {gap.item_id: gap for gap in available.gaps}
            summaries: list[TurnSummaryDTO] = []
            for span, root in zip(spans, root_ids, strict=True):
                projection = projections[span.turn_id]
                detail = self._load_indexed_span(session_id, span, snapshot=snapshot, chain=chain,
                                                 records=[], projection=projection, include=include)
                turn = summary(detail)
                if root in gaps:
                    turn.history_gaps = [TurnHistoryGapDTO(
                        item_id=root, logical_item_ordinal=span.root_logical_item_ordinal, reason=gaps[root].reason,
                    )]
                elif root is not None:
                    turn.input_summary, _ = visible_input(roots[root], project_annotations(roots[root]))
                turn.final_item_id = projection.get("final_item_id")
                summaries.append(turn)
            return [], summaries, []
        record_roles = (
            {"user"}
            if include_fields & {"user", "internal"}
            else set()
        )
        if "activity_outline" not in include_fields and not include_fields.isdisjoint(_ASSISTANT_HISTORY_FIELDS):
            record_roles.add("assistant")
        tool_kinds: set[str] = set()
        if "tool_call" in include_fields:
            tool_kinds.add("tool_call")
            record_roles.add("assistant")
        required_sequences: dict[str, set[int]] = {}
        for span in spans:
            projection = projections.get(span.turn_id)
            if projection is None:
                raise RuntimeError(
                    f"canonical Turn 缺少 history projection: {span.turn_id}"
                )
            final_sequence = projection.get("final_message_sequence")
            if (
                isinstance(final_sequence, int)
                and not isinstance(final_sequence, bool)
                and "assistant" in include_fields
            ):
                required_sequences.setdefault(span.turn_id, set()).add(final_sequence)
            if "tool_result" in include_fields and item_ids is None:
                # tool_calls 的执行结果指针会被后续提交替换。历史以本页
                # canonical 投影选中的原结果位置补读正文，普通页和分支一致。
                for item in projection["activity_items"]:
                    if item.get("kind") != "tool_result":
                        continue
                    sequence = item.get("result_message_sequence")
                    if sequence is None:
                        continue
                    if selected_tool_call_ids is not None:
                        identity = ItemProjectionIdentity.from_dict(
                            {"model_call_id": item.get("model_call_id")}
                        )
                        if not any(
                            matches_tool_call_id(identity, item["tool_call_id"], selected_id)
                            for selected_id in selected_tool_call_ids
                        ):
                            continue
                    required_sequences.setdefault(span.turn_id, set()).add(sequence)
        if selected_tool_call_ids is not None:
            # 定点补载不读取该 Turn 的其它 assistant/tool message；同一
            # assistant message 内未命中的 call 由 mapper 再次过滤。
            record_roles.discard("assistant")
        if item_ids is not None:
            record_roles.clear()
            tool_kinds.clear()
            required_sequences.clear()
        message_gaps = {}
        records_by_turn = self._context_reader.read_projection_records_batch(
            snapshot,
            turn_ids=[span.turn_id for span in spans],
            chain=chain,
            message_roles=record_roles,
            tool_kinds=tool_kinds,
            tool_call_ids=selected_tool_call_ids,
            required_sequences=required_sequences,
            queued_roots=queued_roots, history_gaps=message_gaps,
        )
        if item_ids is not None:
            records_by_turn = {}
        items: list[TurnDetailDTO] = []
        summaries = []
        notices = {} if item_ids is not None else read_notice_parts(self._context_reader, snapshot, chain,
            turn_ids=[context_turn_id] if context_turn_id else [span.turn_id for span in spans],
            execution_ids=[] if context_turn_id else list(dict.fromkeys(entry.execution_id for entry in internal_entries)),
            anchor_context=anchor_context, target=target, segment=segment)
        remaining_output_bytes = max(0, budget.limits.bytes - budget.bytes_used)
        # 先为窗口末端分配正文预算，避免旧回复耗尽预算后截空最新回复。
        # DTO 仍按请求的原顺序返回。
        for span in reversed(spans):
            projection = projections[span.turn_id]
            for gap in message_gaps.get(span.turn_id, ()):
                if gap.item_id == projection["root_input_item_id"]:
                    ordinal = span.root_logical_item_ordinal
                else:
                    ordinal = next((pos[1] for pos in projection["user_supplements"].values() if pos[0] == gap.item_id), None)
                projection["history_gaps"].setdefault(gap.item_id, (ordinal, gap))
            detail = self._load_indexed_span(
                session_id,
                span,
                snapshot=snapshot,
                chain=chain,
                records=records_by_turn.get(span.turn_id, []),
                projection=projections.get(span.turn_id),
                load_tool_payload=load_tool_payload,
                include=include,
                tool_call_ids=selected_tool_call_ids,
            )
            if projections[span.turn_id].get("activity_has_more") is True:
                detail.detail_truncated = True
            if item_ids is not None:
                detail_ids = tuple(dict.fromkeys(
                    part.source.item_id for part in detail.response_items
                    if part.kind != "compaction_summary" and (part.projection == "detail" or part.kind == "content")
                ))
                if detail_ids:
                    canonical = [projection["selected_items"][item_id] for item_id in detail_ids]
                    detail.response_items = enrich_selected_items(detail.response_items, canonical, include=frozenset(include))
                    for part in detail.response_items:
                        if part.kind != "tool_result" or part.projection != "detail":
                            continue
                        item = projection["selected_items"][part.source.item_id]
                        try:
                            output = read_tool_result_output(item, self._tool_outputs, remaining_output_bytes, snapshot=snapshot)
                        except (FileNotFoundError, ToolOutputChangedError):
                            part.tool_detail_state = "expired"
                            continue
                        if output is None:
                            if "content" not in item.payload:
                                part.tool_detail_state = "not_retained"
                            continue
                        text, size = output
                        if text is not None:
                            remaining_output_bytes -= size
                        if text is None or len(text) > budget.limits.item_chars:
                            part.tool_detail_state = "limited"
                        else:
                            part.text = part.result = text
            detail.response_items.extend(notices.get(span.turn_id, ()))
            if activity_limit is None and item_ids is None:
                summaries.append(summary(
                    project_detail(
                        detail,
                        DEFAULT_INITIAL_INCLUDE,
                        summary_budget,
                    )))
            items.append(project_detail(detail, include, budget))
        items.reverse()
        summaries.reverse()
        internal_executions = build_internal_execution_history(internal_entries, include=include, budget=budget)
        for execution in internal_executions:
            execution.response_items.extend(notices.get(execution.execution_id, ()))
        return items, summaries, internal_executions

    def _project_page(
        self,
        session_id: str,
        view: HistoryReadView,
        spans: list[IndexedTurnSpan],
        *,
        include: tuple[TurnHistoryInclude, ...],
        next_cursor: str | None,
        has_more: bool,
        projection_epoch: int,
        before_cursor: str | None = None,
        after_cursor: str | None = None,
        has_before: bool = False,
        has_after: bool = False,
        internal_entries: tuple[InternalExecutionHistoryEntry, ...] = (),
        anchor_context: ContextNoticeAnchorDTO | None = None,
        context_turn_id: str | None = None,
        tool_call_ids: tuple[str, ...] = (),
        item_ids: tuple[str, ...] | None = None,
        activity_limit: int | None = None,
        projections: dict[str, dict[str, object]] | None = None,
    ) -> TurnHistoryPageDTO:
        budget = HistoryProjectionBudget()
        summary_budget = HistoryProjectionBudget()
        items, summaries, executions = {}, {}, []
        for index, part in reversed(tuple(enumerate(view.slices))):
            local = part is view.local_slice
            selected = [
                span
                for span in spans
                if (local and span.root_logical_item_ordinal is None)
                or (
                    span.root_logical_item_ordinal is not None
                    and part.owns_turn(span.ordinal)
                )
            ]
            entries = internal_entries if local else ()
            part_anchor = (
                anchor_context
                if (
                    any(span.turn_id == context_turn_id for span in selected)
                    or context_turn_id is None
                    and local
                )
                else None
            )
            if not selected and not entries and part_anchor is None:
                continue
            history = part.history
            details, projected_summaries, projected_executions = self._project_slice(
                session_id,
                selected,
                snapshot=history.snapshot,
                chain=history.chain,
                include=include,
                internal_entries=entries,
                anchor_context=part_anchor,
                context_turn_id=context_turn_id if part_anchor else None,
                budget=budget,
                summary_budget=summary_budget,
                target=view if view.shared else None,
                segment=index if view.shared else None,
                tool_call_ids=tool_call_ids,
                item_ids=item_ids,
                activity_limit=activity_limit,
                projections=projections,
            )
            for collection, turns in ((items, details), (summaries, projected_summaries)):
                for turn in turns:
                    turn.source_view_id = (
                        history.view_id if not view.shared else view.view_id
                    )
                    turn.source_view_revision = view.revision
                    self._place_response_items(turn.response_items, part.item_offset)
                    if part.item_offset:
                        self._place_gaps(turn.history_gaps, part.item_offset, root_id=turn.root_input_item_id)
                        for message in turn.user_messages:
                            if message.logical_item_ordinal is not None:
                                message.logical_item_ordinal += part.item_offset
                    collection[turn.turn_id] = turn
            for execution in projected_executions:
                self._place_response_items(execution.response_items, part.item_offset)
                self._place_gaps(execution.history_gaps, part.item_offset)
                executions.append(execution)
        return TurnHistoryPageDTO(
            items=[] if "input_preview" in include else [items[span.turn_id] for span in spans],
            summaries=[
                summaries[span.turn_id] for span in spans if span.turn_id in summaries
            ],
            internal_executions=executions,
            source_view_id=view.view_id,
            source_view_revision=view.revision,
            next_cursor=next_cursor,
            has_more=has_more,
            before_cursor=before_cursor,
            after_cursor=after_cursor,
            has_before=has_before,
            has_after=has_after,
            projection_epoch=projection_epoch,
        )

    @staticmethod
    def _place_gaps(gaps: list[TurnHistoryGapDTO], offset: int, *, root_id: str | None = None) -> None:
        # 根坐标由目标 Turn 窗口给出；仅平移来自物理段的局部成员坐标。
        if offset:
            for index, gap in enumerate(gaps):
                if gap.logical_item_ordinal is not None and gap.item_id != root_id:
                    gaps[index] = gap.model_copy(update={"logical_item_ordinal": gap.logical_item_ordinal + offset})

    @staticmethod
    def _place_response_items(parts: list[TurnResponseItemDTO], offset: int) -> None:
        if not offset:
            return
        for index, part in enumerate(parts):
            # 摘要和详情可共享原投影，平移时仅替换当前列表的引用。
            source = part.source
            updates = {}
            if source.logical_item_ordinal is not None:
                updates["source"] = source.model_copy(
                    update={
                        "logical_item_ordinal": source.logical_item_ordinal + offset
                    }
                )
            if part.context_anchor_ordinal is not None:
                updates["context_anchor_ordinal"] = part.context_anchor_ordinal + offset
            if updates:
                parts[index] = part.model_copy(update=updates)
