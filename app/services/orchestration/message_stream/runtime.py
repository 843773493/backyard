from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from io import StringIO
from typing import Protocol

from langchain_core.messages import AIMessage

from app.abstractions.turn_terminal_status import ToolResultCompletion
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ToolExecutionEvidence,
)
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    scoped_tool_call_id,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.runtime import ModelCallRecord
from app.services.infrastructure.message_stream_store import MessageStreamWriter
from app.services.infrastructure.rollout_context.runtime.stream_accumulator import (
    CanonicalBlockAccumulator,
)
from app.services.orchestration.event_stream.tool_events import (
    build_tool_display_context,
)
from app.services.orchestration.message_stream.activities import (
    ActivityHandlerRegistry,
    ActivityRuntime,
)
from app.services.orchestration.message_stream.block_assembly import (
    MessageStreamBlockAssemblyMixin,
)
from app.services.orchestration.message_stream.finalization import (
    MessageStreamFinalizationMixin,
)
from app.services.orchestration.message_stream.tool_calls import (
    ActiveToolExecution,
    MessageStreamToolCallsMixin,
    PendingToolCompletion,
    ToolCallbackBinding,
)

NormalizedBlockObserver = Callable[[str, Mapping[str, object]], Awaitable[None]]


class CanonicalItemSink(Protocol):
    async def __call__(
        self, items: Sequence[CanonicalItemRecord], *, context_selected: bool = True,
        blocks: Sequence[tuple[str, str, int, str]] = (),
    ) -> None: ...


ToolResultSink = Callable[[ToolResultCompletion], Awaitable[CanonicalItemRecord]]
ModelCallRegistrar = Callable[[str, int, str], Awaitable[str | None]]
class ModelCallOutcomeSink(Protocol):
    async def __call__(self, model_call_id: str, outcome: str, *, exclude_output: bool = False) -> None: ...


class MessageStreamRuntime(
    MessageStreamBlockAssemblyMixin,
    MessageStreamToolCallsMixin,
    MessageStreamFinalizationMixin,
):
    """把模型 chunk 和 AgentLoop 生命周期提交到同一个消息流 writer。"""

    def __init__(
        self,
        writer: MessageStreamWriter | None,
        *,
        normalized_block_observer: NormalizedBlockObserver | None = None,
        activity_registry: ActivityHandlerRegistry | None = None,
        canonical_item_sink: CanonicalItemSink | None = None,
        tool_result_sink: ToolResultSink | None = None,
        canonical_turn_id: str | None = None,
        model_call_registrar: ModelCallRegistrar | None = None,
        model_call_outcome_sink: ModelCallOutcomeSink | None = None,
    ) -> None:
        self.writer = writer
        self.activities = (
            ActivityRuntime(writer, activity_registry or ActivityHandlerRegistry())
            if writer is not None
            else None
        )
        self._normalized_block_observer = normalized_block_observer
        self._canonical_item_sink = canonical_item_sink
        self._tool_result_sink = tool_result_sink
        self._canonical_turn_id = canonical_turn_id
        self._model_call_registrar = model_call_registrar
        self._model_call_outcome_sink = model_call_outcome_sink
        self._canonical_block_accumulator: CanonicalBlockAccumulator | None = None
        self._canonical_block_accumulators: dict[str, CanonicalBlockAccumulator] = {}
        self._sealed_canonical_model_call_ids: set[str] = set()
        self._model_execution_ids: dict[str, str] = {}
        self._pending_model_starts: dict[str, asyncio.Future[None]] = {}
        self._completed_model_call_ids: set[str] = set()
        self._adopted_calls: set[str] = set()
        self._pending_canonical_blocks: list[dict[str, object]] = []
        self.current_model_call_id: str | None = None
        self.current_attempt = 0
        # dict 保留插入顺序，关闭事件可按激活顺序发出且只遍历当前活动项。
        self._active_block_ids: dict[str, None] = {}
        self._closing_blocks: set[str] = set()
        self._active_block_order: list[str] = []
        self._block_metadata: dict[str, tuple[int, str]] = {}
        self._block_local_seq: dict[str, int] = {}
        self._block_model_call_ids: dict[str, str | None] = {}
        self._normalized_text_chunks_by_block: dict[str, list[str]] = {}
        self._normalized_block_model_call_ids: dict[str, str | None] = {}
        self._tool_call_ids_by_index: dict[tuple[str | None, int], str] = {}
        self._tool_call_indexes_by_id: dict[str, int] = {}
        self._tool_call_order: list[str] = []
        self._tool_call_names_by_id: dict[str, str] = {}
        self._tool_call_arguments: dict[str, StringIO] = {}
        self._tool_call_arguments_complete: dict[str, bool] = {}
        self._provider_tool_call_ids_by_id: dict[str, str] = {}
        self._tool_call_ids_by_provider_key: dict[tuple[str | None, str], str] = {}
        self._tool_invocation_ids_by_call_id: dict[str, str] = {}
        self._tool_call_model_call_ids: dict[str, str | None] = {}
        self._claimed_tool_call_ids: set[str] = set()
        self._completed_tool_call_ids: set[str] = set()
        self._completed_tool_result_call_ids: set[str] = set()
        self._completed_tool_result_execution_by_call_id: dict[str, str] = {}
        self._completed_tool_execution_ids: set[str] = set()
        self._active_tool_executions: dict[str, ActiveToolExecution] = {}
        self._pending_tool_completions: dict[str, PendingToolCompletion] = {}
        self._pending_tool_starts: dict[str, asyncio.Future[tuple[str, str]]] = {}
        self._tool_call_bindings_by_callback_run_id: dict[str, asyncio.Future[ToolCallbackBinding]] = {}
        self._resuming_tool_executions: dict[str, str] = {}
        self._stream_state_lock = asyncio.Lock()
        self._tool_completion_lock = asyncio.Lock()
        self._model_completed = False
        self._interruption_facts_finalized = False

    async def _emit_block(
        self, event_type: str, payload: dict[str, object], model_call_id: str | None,
    ) -> None:
        if self.writer is None:
            await self._observe_normalized_block(event_type, payload)
            return
        await self.writer.emit(
            event_type, payload, model_call_id=model_call_id, block_id=str(payload["block_id"]),
            on_committed=self._observe_normalized_block,
        )

    async def _observe_normalized_block(
        self, event_type: str, payload: Mapping[str, object],
    ) -> None:
        if self._normalized_block_observer is not None:
            await self._normalized_block_observer(event_type, payload)

    async def restore_pending_model(self, assistant: AIMessage, model_call: ModelCallRecord) -> None:
        """模型身份由已核验的固定 checkpoint 和 Rollout 提供，流只贡献原工具与展示事实。"""
        model_call_id = model_call.model_call_id
        snapshot = (await self.writer.snapshot())["payload"] if self.writer is not None else None
        if snapshot is not None:
            if (snapshot["stream_status"] != "open"
                    or (snapshot["session_id"], snapshot["thread_id"]) != (model_call.session_id, model_call.thread_id)
                    or snapshot.get("execution_id") not in (None, model_call.execution_id)):
                raise RuntimeError("恢复 checkpoint 与原 TurnStream 的 execution/状态不一致")
            if snapshot["current_model_call_id"] is None:
                # 进程重启后展示从零开始，必须有相同执行登记和一致的未闭合工具。
                if (snapshot.get("execution_id") != model_call.execution_id or snapshot["snapshot_seq"] != 0
                        or snapshot["current_attempt"] != 0):
                    raise RuntimeError("恢复 checkpoint 缺少原执行的展示代起点")
            elif snapshot["current_model_call_id"] != model_call_id:
                raise RuntimeError("恢复 checkpoint 与原 TurnStream 的 ModelCall/状态不一致")
            elif snapshot["current_attempt"] != model_call.attempt:
                raise RuntimeError("恢复 checkpoint 与原 TurnStream 的 model attempt 不一致")
            for block in snapshot["blocks"]:
                block_id = block["block_id"]
                self._active_block_order.append(block_id)
                self._block_metadata[block_id] = (block["block_index"], block["carrier_type"])
                self._block_model_call_ids[block_id] = block.get("model_call_id")
                if block["status"] == "running":
                    self._active_block_ids[block_id] = None
        self.current_model_call_id = model_call_id
        self.current_attempt = model_call.attempt
        self._model_execution_ids[model_call_id] = model_call.execution_id
        self._completed_model_call_ids.add(model_call_id)
        self._sealed_canonical_model_call_ids.add(model_call_id)
        identity = ItemProjectionIdentity(projection_message_id=assistant.id, model_call_id=model_call_id)
        for index, call in enumerate(assistant.tool_calls):
            provider_id = provider_tool_call_id(identity, call["id"])
            call_id = scoped_tool_call_id(model_call_id, provider_id)
            self._tool_call_order.append(call_id)
            self._tool_call_ids_by_index[(model_call_id, index)] = call_id
            self._tool_call_indexes_by_id[call_id] = index
            self._tool_call_names_by_id[call_id] = call["name"]
            self._tool_call_arguments[call_id] = StringIO()
            self._tool_call_arguments[call_id].write(json.dumps(call["args"], ensure_ascii=False))
            self._tool_call_arguments_complete[call_id] = True
            self._provider_tool_call_ids_by_id[call_id] = provider_id
            self._tool_call_ids_by_provider_key[(model_call_id, provider_id)] = call_id
            self._tool_call_model_call_ids[call_id] = model_call_id
            self._tool_invocation_id_for(call_id)
        if snapshot is not None:
            for call in snapshot["tool_calls"]:
                if call["tool_call_id"] in self._tool_call_model_call_ids and call["status"] == "completed":
                    self._completed_tool_call_ids.add(call["tool_call_id"])
            for execution in snapshot["tool_executions"]:
                call_id = execution["tool_call_id"]
                if execution["status"] == "running":
                    index = self._tool_call_indexes_by_id.get(call_id)
                    if index is None:
                        raise RuntimeError("未闭合工具缺少恢复 checkpoint 的原调用")
                    # checkpoint 保存扩展信封，执行事件保存解析后的目标名称。
                    call = assistant.tool_calls[index]
                    target = build_tool_display_context(raw_tool_name=call["name"], raw_tool_args=call["args"])
                    if (execution.get("model_call_id", snapshot["current_model_call_id"]) != model_call_id
                            or execution["tool_name"] != target.tool_name
                            or execution.get("tool_invocation_id") != self._tool_invocation_id_for(call_id)
                            or execution.get("tool_attempt_id") != execution["tool_execution_id"]):
                        raise RuntimeError("未闭合工具与恢复 checkpoint 的原调用不一致")
                if call_id in self._tool_call_model_call_ids:
                    execution_id = execution["tool_execution_id"]
                    if call_id in self._resuming_tool_executions:
                        raise RuntimeError("同一 pending tool call 存在多个原 attempt")
                    # 已开始的 attempt 证明声明已分派。历史交接后快照可以只保留 attempt，
                    # pending write 也可能直接交付结果，不再经过 on_tool_start。
                    self._completed_tool_call_ids.add(call_id)
                    self._resuming_tool_executions[call_id] = execution_id
                    if execution["status"] == "running":
                        self._active_tool_executions[execution_id] = ActiveToolExecution(
                            call_id, execution["tool_name"],
                            ToolExecutionEvidence.from_started_snapshot(snapshot, execution)
                            if execution.get("started_at") is not None else None,
                        )
                    else:
                        self._completed_tool_execution_ids.add(execution_id)
                        self._completed_tool_result_call_ids.add(call_id)
                        self._completed_tool_result_execution_by_call_id[call_id] = execution_id

    def is_resumed_tool_call(self, model_call_id: str, tool_call_id: str) -> bool:
        """只有原 stream 已登记的工具 attempt 可能已执行，未开始的新调用仍可正常发送。"""
        provider_id = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model_call_id), tool_call_id)
        return scoped_tool_call_id(model_call_id, provider_id) in self._resuming_tool_executions

    def resumed_tool_execution_id(self, tool_call_id: str, callback_run_id: str) -> str:
        """续接原未终态 attempt；新 LangGraph callback ID 只用于本次事件关联。"""
        return self._resuming_tool_executions.get(tool_call_id, callback_run_id)
