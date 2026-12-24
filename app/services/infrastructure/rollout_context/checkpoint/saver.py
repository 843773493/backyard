"""基于 rollout 增量日志的 LangGraph CheckpointSaver。"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Self

from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.abstractions.session_context import SessionContextAssemblySummary
from app.core.execution_admission_context import require_current_execution_admission
from app.core.history_loading import HistoryLoadingConfig
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    scoped_tool_call_id,
)
from app.domain.itemized.mutation_intents import (
    MutationIntentOwner,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.runtime import ProvenanceEdge
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidencePage,
    HistoryEvidenceRequest,
)
from app.schemas.internal_v2.message_stream import TranscriptHistoryVersionDTO
from app.schemas.internal_v2.turn import (
    TranscriptContextNoticesDTO,
    TurnHistoryLoadRequest,
    TurnHistoryPageDTO,
    TurnSummaryDTO,
)
from app.schemas.internal_v2.turn_search import (
    ThreadItemInspectionDTO,
    ThreadItemInspectionRequest,
    ThreadToolResultListDTO,
    TurnMessageSearchRequest,
    TurnMessageSearchResultsDTO,
)
from app.services.infrastructure.attachment_blob_catalog.store import (
    AttachmentBlobStore,
)
from app.services.infrastructure.rollout_context.activation.lineage import (
    ActivationLineageBodyStore,
)
from app.services.infrastructure.rollout_context.activation.store import (
    ResourceActivationStore,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_copy import (
    CheckpointForkCopy,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_owner import (
    CheckpointForkOwner,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_recovery import (
    CheckpointForkRecovery,
)
from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
    CheckpointForkSource,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.mutation.mutation_intents import (
    SessionThreadMutationIntents,
)
from app.services.infrastructure.rollout_context.checkpoint.mutation.saver_mutation_intents import (
    RolloutMutationIntentPortMixin,
    _append_intent_for,
    _AppendIntentBatch,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_epoch_transition import (
    ContextEpochTransitionOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_owner import (
    ContextOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_plan_registry import (
    ContextPlanRegistryOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_reconciliation import (
    ContextReconciliationMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_replay import (
    ContextReplayMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_source import (
    ContextSourceOverlayMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_source_control_port import (
    ContextSourceControlOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.internal_execution_control import (
    InternalExecutionControlOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.runtime_execution import (
    RuntimeExecutionOwnerMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.checkpoint.runtime.async_api import (
    RolloutLangGraphAsyncMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.runtime.langgraph_api import (
    RolloutLangGraphCheckpointMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.writer import (
    RolloutAppendWriter,
)
from app.services.infrastructure.rollout_context.execution.thread_notices import (
    ThreadNoticeStore,
)
from app.services.infrastructure.rollout_context.execution.user_questions import (
    UserQuestionStore,
)
from app.services.infrastructure.rollout_context.runtime.composer import (
    ContextPlanComposer,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.activation_context import (
    FrozenResourceContextFamily,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    ContextPlanDetailStore,
)
from app.services.infrastructure.rollout_context.runtime.reconciliation import (
    ContextReconciliation,
)
from app.services.infrastructure.rollout_context.store import (
    RolloutContextStore,
)
from app.services.infrastructure.rollout_history.message_search import (
    MessageSearchBudget,
)

if TYPE_CHECKING:
    from app.services.infrastructure.agent_memory.store import MemoryView
    from app.services.infrastructure.rollout_history.reader import RolloutHistoryReader


from app.services.infrastructure.rollout_context.checkpoint.owner.derived_execution import (
    DerivedExecutionOwnerMixin,
)


class RolloutCheckpointSaver(
    DerivedExecutionOwnerMixin,
    InternalExecutionControlOwnerMixin,
    RuntimeExecutionOwnerMixin,
    RolloutMutationIntentPortMixin,
    ContextPlanRegistryOwnerMixin,
    ContextOwnerMixin,
    ContextSourceOverlayMixin,
    ContextSourceControlOwnerMixin,
    ContextEpochTransitionOwnerMixin,
    ContextReconciliationMixin,
    ContextReplayMixin,
    RolloutLangGraphAsyncMixin,
    RolloutLangGraphCheckpointMixin,
    BaseCheckpointSaver[str],
    AbstractContextManager,
    AbstractAsyncContextManager,
):
    """将 messages channel 作为 rollout 增量记录，其它 channel 随 checkpoint 保存。"""

    def __init__(
        self,
        sessions_dir: str | Path,
        *,
        serde: JsonPlusSerializer | None = None,
        storage: RolloutContextStore | None = None,
        writer: RolloutAppendWriter | None = None,
        context_reader: RolloutContextReader | None = None,
        history_reader: RolloutHistoryReader | None = None,
        detail_store: ContextPlanDetailStore | None = None,
        attachment_store: AttachmentBlobStore | None = None,
        frozen_context_sources: tuple[FrozenResourceContextFamily, ...] = (),
        read_memory_view: Callable[[], MemoryView] | None = None,
    ) -> None:
        super().__init__(serde=serde)
        self._serde = serde or JsonPlusSerializer()
        self._attachment_store = attachment_store
        self.frozen_context_sources = frozen_context_sources
        self.read_memory_view = read_memory_view
        self._storage = storage or RolloutContextStore(
            sessions_dir,
            serde=self._serde,
            message_codec=LangChainMessageCodec(),
            attachment_ref_projector=attachment_store.project_attachment if attachment_store is not None else None,
        )
        self._writer = writer or RolloutAppendWriter(
            sessions_dir,
            storage=self._storage,
        )
        self.user_questions = UserQuestionStore(self._storage.storage)
        self.thread_notices = ThreadNoticeStore(self._storage.storage, self._storage.executions)
        self._context_reader = context_reader or RolloutContextReader(self._storage)
        # 历史 DTO 读取器属于 Saver 内部实现，业务层只依赖本类。
        if history_reader is None:
            from app.services.infrastructure.rollout_history.reader import (
                RolloutHistoryReader,
            )

            history_reader = RolloutHistoryReader(self._context_reader)
        self._history_reader = history_reader
        self._detail_store = detail_store or ContextPlanDetailStore(
            sessions_dir,
        )
        self._resource_activation_store = ResourceActivationStore(
            self._storage, ActivationLineageBodyStore(self._storage, self._detail_store),
        )
        self._context_plan_composers: dict[
            tuple[str, str, str], ContextPlanComposer
        ] = {}
        # 这是当前进程的 context view 变化记录，不是第二份持久化事实。
        # storage manifest/source_overlays 仍是恢复后的权威状态；每次对外暴露
        # reconciliation 前都会用已提交 manifest 校准内存记录。
        self._context_reconciliations: dict[
            tuple[str, str, str], ContextReconciliation
        ] = {}
        # request-only 正文只能存在当前进程的实时 view；SQLite/JSONL 只保留
        # contribution 的 identity、revision 和 hash。该缓存不会进入
        # ContextAssemblySnapshot 或任何 canonical history。
        self._request_only_content: dict[tuple[str, str, str, str], object] = {}
        # draft 修订和不同 plan 的同名贡献不能污染全局 source cache。
        # 此 view 只服务于尚未 sealed 的 plan，最终正文仍由 detail store 持有。
        self._plan_request_content: dict[tuple[str, str, str, str, str], object] = {}
        # ModelRequest middleware 在 provider handler 之前封存 assembly，但
        # LangChain 的 model-start event 才会给出真实 model_call_id。按
        # session/namespace/execution 暂存已 sealed plan，event 到达后只消费同一
        # assembly；这不是第二份事实，SQLite snapshot 才是权威。
        self._pending_sealed_dispatches: dict[
            tuple[str, str, str, str], list[dict[str, object]]
        ] = {}
        # SessionThread mutation intent 的 per-owner facade 注册表；saver 是多
        # session 单例，facade 只服务单个 (session_id, thread_id) owner。
        self._mutation_intent_facades: dict[
            MutationIntentOwner, SessionThreadMutationIntents
        ] = {}
        # 正在经 intent 端口消费的 append 批；由 append_items 持锁注册/清理。
        self._append_intent_batches: dict[MutationIntentOwner, _AppendIntentBatch] = {}
        self._lock = threading.RLock()
        fork_source = CheckpointForkSource(
            checkpoint=self, storage=self._storage, context_reader=self._context_reader,
            attachment_store=attachment_store,
        )
        self.forks = CheckpointForkOwner(
            storage=self._storage, source=fork_source,
            copy=CheckpointForkCopy(
                checkpoint=self, source=fork_source, storage=self._storage,
            ),
            recovery=CheckpointForkRecovery(storage=self._storage, source=fork_source),
        )


    def append_items(
        self,
        session_id: str,
        items: Sequence[object],
        *,
        thread_id: str,
        checkpoint_ns: str = "",
        context_selected: bool = True,
    ) -> tuple[int, ...]:
        """由 Saver owner 以 AppendCanonicalItemIntent 追加 canonical items。

        真实 append 调用点在此表达为 typed intent，经唯一 SessionThread
        mutation owner 校验（owner 一致 + 幂等键去重）后进入同一 storage
        事务；重复消费、owner 不匹配、intent 构造失败都显式抛出。
        """
        if not all(isinstance(item, CanonicalItemRecord) for item in items):
            raise TypeError("canonical item sink 只接受 CanonicalItemRecord")
        typed_items = tuple(items)
        if not typed_items:
            raise ValueError("append_items 至少需要一个 canonical item")
        if checkpoint_ns:
            # SessionThread owner 身份由调用方显式提供；checkpoint_ns 只标识 rollout namespace。
            raise ValueError(
                "canonical append intent 不接受非空 checkpoint_ns: "
                f"{checkpoint_ns!r} (session_id={session_id!r})"
            )
        admission = require_current_execution_admission(langgraph_thread_id=thread_id)
        if (admission.session_id, admission.thread_id) != (session_id, thread_id):
            raise RuntimeError(
                "canonical append owner 与 execution admission 不一致: "
                f"append=({session_id},{thread_id}), "
                f"admission=({admission.session_id},{admission.thread_id})"
            )
        owner = MutationIntentOwner(session_id=session_id, thread_id=thread_id)
        if any(item.turn_id != admission.turn_id for item in typed_items):
            raise RuntimeError(
                "canonical append item Turn attribution 与 execution admission 不一致: "
                f"execution_id={admission.execution_id}"
            )
        # 先构造全部 intent：任一字段不合法都在触碰 storage 前显式失败。
        intents = tuple(
            _append_intent_for(owner, item, execution_id=admission.execution_id)
            for item in typed_items
        )
        with self._lock:
            facade = self._mutation_intent_facade(owner)
            # 首个 intent 会提交整批，必须先排除后续重复项，避免已落盘后才拒绝。
            facade.validate_batch(intents)
            batch = _AppendIntentBatch(
                owner=owner,
                checkpoint_ns=checkpoint_ns,
                execution_id=admission.execution_id,
                records=typed_items,
                item_ids=frozenset(item.item_id for item in typed_items),
                context_selected=context_selected,
            )
            self._append_intent_batches[owner] = batch
            try:
                for intent in intents:
                    facade.consume(intent)
            finally:
                self._append_intent_batches.pop(owner, None)
        if batch.commit_ids is None:
            raise RuntimeError("append intent 批未被 owner 端口提交")
        return batch.commit_ids


    def get_context_assembly(
        self,
        session_id: str,
        thread_id: str,
        *,
        assembly_id: str,
        checkpoint_ns: str = "",
    ) -> ContextAssemblySnapshot:
        """由 Saver 提供已提交 assembly，屏蔽底层 SQLite 读取。"""
        return self._storage.assemblies.get_context_assembly(
            session_id,
            thread_id,
            assembly_id=assembly_id,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )

    def list_context_assembly_summaries(
        self, session_id: str, thread_id: str,
    ) -> tuple[SessionContextAssemblySummary, ...]:
        """由同一封存清单提供摘要，不恢复列表未消费的历史正文。"""
        return self._storage.assemblies.list_context_assembly_summaries(session_id, thread_id)



    def register_provenance_edge(
        self,
        session_id: str,
        thread_id: str,
        edge: ProvenanceEdge,
        *,
        checkpoint_ns: str = "",
    ) -> None:
        """通过 Saver 持久化 item/replay/fork provenance。"""
        self._storage.storage.register_provenance_edge(
            session_id,
            thread_id,
            edge,
            checkpoint_ns=checkpoint_ns,
        )

    def bootstrap_history(
        self,
        session_id: str,
        thread_id: str,
        *,
        policy: HistoryLoadingConfig | None = None,
    ) -> tuple[TurnSummaryDTO | None, str | None, int]:
        """通过内部历史 reader 生成会话 bootstrap。"""
        latest, older_cursor, projection_epoch = self._history_reader.bootstrap(
            session_id,
            thread_id,
            policy=policy,
        )
        return latest, older_cursor, projection_epoch

    def transcript_history_version(self, session_id: str, thread_id: str) -> TranscriptHistoryVersionDTO:
        return self._history_reader.transcript_version(session_id, thread_id)

    def transcript_item_anchors(
        self, session_id: str, thread_id: str, items: Sequence[CanonicalItemRecord],
        *, checkpoint_ns: str,
    ) -> dict[str, dict[str, object]]:
        """只为已提交且被实际来源 view 选中的 Item 发布定位。"""
        candidates: dict[str, tuple[str, dict[str, object]]] = {}
        block_ids: dict[object, int] = {}
        calls_with_tools = {identity.model_call_id for item in items
                            if item.semantic_kind == "tool_call" and item.status == "completed"
                            and (identity := item.projection_identity) is not None}
        for item in items:
            if item.status != "completed":
                continue
            identity = item.projection_identity
            if (call_id := item.tool_call_id) is not None:
                if identity is not None and identity.model_call_id is not None:
                    call_id = scoped_tool_call_id(identity.model_call_id, provider_tool_call_id(identity, call_id))
                candidates[item.item_id] = ("tool.items_committed", {
                    "item_id": item.item_id, "tool_call_id": call_id,
                    "is_result": item.semantic_kind == "tool_result",
                    **({"carrier_type": "image"} if item.has_read_file_image else {}),
                })
            elif (item.turn_id is not None and identity is not None and identity.block_id is not None
                  and (item.semantic_kind == "reasoning" or item.semantic_kind == "assistant_output"
                       and identity.model_call_id in calls_with_tools)):
                # 同批工具声明确认这是过程输出。其它可能成为最终回复的正文等 Turn 终态交接。
                block_ids[identity.block_id] = block_ids.get(identity.block_id, 0) + 1
                candidates[item.item_id] = ("block.items_committed", {
                    "item_id": item.item_id, "block_id": identity.block_id,
                    "model_call_id": identity.model_call_id, "block_index": identity.block_index,
                })
        if not candidates:
            return {}
        with self._context_reader.open_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
            view_id = self._context_reader.active_view_id(snapshot)
            selected = snapshot.connection.execute(
                "SELECT DISTINCT requested.value FROM json_each(?) requested "
                "CROSS JOIN context_membership_item_ids item ON item.item_id=requested.value "
                "CROSS JOIN context_view_item_blocks ref USING(block_id) "
                "WHERE ref.view_id=? AND item.visible=1 AND item.context_selected=1",
                (json.dumps(tuple(candidates)), view_id),
            )
            anchors: dict[str, list[dict[str, object]]] = {}
            for (item_id,) in selected:
                event, item = candidates[item_id]
                if event == "block.items_committed" and block_ids[item["block_id"]] != 1:
                    continue
                anchors.setdefault(event, []).append(item)
            return {event: {"view_id": view_id, "view_revision": snapshot.manifest.history_view_revision,
                            "items": records} for event, records in anchors.items()}

    def transcript_context_notices(
        self, session_id: str, thread_id: str, *, execution_id: str,
        turn_id: str, turn_stream_id: str, event_seq: int, model_call_id: str, recovery: bool,
    ) -> TranscriptContextNoticesDTO | None:
        return self._history_reader.transcript_context_notices(
            session_id, thread_id, execution_id=execution_id, turn_id=turn_id, turn_stream_id=turn_stream_id,
            event_seq=event_seq, model_call_id=model_call_id, recovery=recovery,
        )

    def mark_turn_terminal_status(
        self,
        *,
        session_id: str,
        thread_id: str,
        turn_id: str,
        status: str,
    ) -> bool:
        """通过 Saver 统一持久化失败、取消和超时等 Turn 终态。"""
        return self._writer.mark_turn_terminal_status(
            session_id=session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            status=status,
        )

    def mark_job_terminal_status(
        self,
        *,
        session_id: str,
        thread_id: str,
        job_id: str,
        status: str,
        interrupt_request_id: str | None = None,
        failure: Mapping[str, object] | None = None,
    ) -> bool:
        return self._writer.mark_job_terminal_status(
            session_id=session_id,
            thread_id=thread_id,
            job_id=job_id,
            status=status,
            interrupt_request_id=interrupt_request_id,
            failure=failure,
        )

    def load_history(
        self,
        session_id: str,
        thread_id: str,
        request: TurnHistoryLoadRequest,
        *,
        policy: HistoryLoadingConfig | None = None,
    ) -> TurnHistoryPageDTO:
        """通过内部历史 reader 读取 projection/detail 历史页面。"""
        return self._history_reader.load(
            session_id,
            thread_id,
            request,
            policy=policy,
        )

    def committed_tool_result_id(
        self, session_id: str, thread_id: str, model_call_id: str, tool_call_id: str,
    ) -> str | None:
        return self._storage.storage.committed_tool_result_id(session_id, thread_id, model_call_id, tool_call_id)

    def inspect_history_item(
        self, session_id: str, thread_id: str, request: ThreadItemInspectionRequest,
    ) -> tuple[ThreadItemInspectionDTO, str]:
        return self._history_reader.inspect_item(session_id, thread_id, request)

    def list_history_tool_results(self, session_id: str, thread_id: str, *, after: int = 0,
                                  limit: int = 100, view_id: str | None = None,
                                  view_revision: int | None = None) -> ThreadToolResultListDTO:
        return self._history_reader.list_tool_results(session_id, thread_id, after=after,
            limit=limit, view_id=view_id, view_revision=view_revision)

    def search_history_messages(
        self, session_id: str, thread_id: str, request: TurnMessageSearchRequest,
        *, budget: MessageSearchBudget | None = None,
    ) -> TurnMessageSearchResultsDTO:
        return self._history_reader.search_messages(session_id, thread_id, request, budget=budget)

    def read_history_evidence(
        self, session_id: str, thread_id: str, request: HistoryEvidenceRequest,
    ) -> HistoryEvidencePage:
        return self._history_reader.read_evidence(session_id, thread_id, request)

    def check_history_evidence_boundary(self, session_id: str, thread_id: str, boundary: str) -> None:
        self._history_reader.check_evidence_boundary(session_id, thread_id, boundary)

    def missing_history_evidence(
        self, session_id: str, thread_id: str, refs: tuple[tuple[str, str], ...],
    ) -> tuple[tuple[str, str], ...]:
        return self._history_reader.missing_evidence(session_id, thread_id, refs)

    def get_next_version(self, current: str | None, channel: None) -> str:
        if current is None:
            current_version = 0
        elif isinstance(current, int):
            current_version = current
        else:
            current_version = int(current.split(".", 1)[0])
        return f"{current_version + 1:032}.{__import__('os').urandom(4).hex()}"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None
