"""仅续接 checkpoint 已冻结的幂等通信工具节点。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import CheckpointTuple
from langgraph.checkpoint.serde.types import INTERRUPT, RESUME
from langgraph.types import Interrupt

from app.agents.graph_binding import (
    GRAPH_FACTORY_REGISTRY,
    GraphBinding,
    GraphBindingUnavailableError,
)
from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.core.checkpoint_config import build_checkpoint_config
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.runtime import ModelCallRecord
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessageWindow,
    acheckpoint_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.event_stream.contracts import AgentEventSource
from app.services.orchestration.execution_step.approval import approval_actions

GRAPH_EXECUTION_METADATA = "backyard_graph_execution"
GRAPH_RECOVERY_SHAPE_METADATA = "backyard_graph_recovery_shape"
GRAPH_RECOVERY_EXTENSIONS_METADATA = "backyard_graph_recovery_extensions"
RECOVERABLE_DIRECT_TOOLS = frozenset({"send_message_to_thread", "wait_for_thread"})
RECOVERABLE_EXTENSION_TOOLS = frozenset({"read_context", "send_channel_message"})


class CheckpointRecoveryRejectedError(RuntimeError):
    """原 execution 缺少完整恢复证据，只能明确收敛为 execution_lost。"""


class UndispatchedApproval(CheckpointRecoveryRejectedError):
    """原检查点仍在等待决定，只有逐一核对过的调用能确认为未执行。"""

    def __init__(self, checkpoint_id: str, model_call_id: str, call_ids: list[str]) -> None:
        super().__init__("工作区后端重启，原检查点待审批的工具未执行，旧决定已失效")
        self.evidence = {"checkpoint_id": checkpoint_id, "model_call_id": model_call_id, "tool_call_ids": call_ids}


@dataclass(frozen=True, slots=True)
class PendingToolCheckpoint:
    checkpoint_id: str
    assistant: AIMessage
    model_call: ModelCallRecord
    assembly_id: str


def graph_execution_metadata(admission: ExecutionAdmission, binding: GraphBinding) -> str:
    # LangGraph saver 只自动从 RunnableConfig 复制标量 metadata。
    return json.dumps([admission.execution_id, *binding.selector_fields()])


def checkpoint_graph_recovery(
    frozen: CheckpointTuple | None, admission: ExecutionAdmission,
) -> tuple[GraphBinding, str]:
    if frozen is None:
        raise CheckpointRecoveryRejectedError("原执行的固定 Graph checkpoint 已不存在")
    if frozen.checkpoint["channel_values"].get("tool_approval_edits"):
        raise CheckpointRecoveryRejectedError("原工具调用经过审批编辑，无法按原调用自动续跑")
    execution = frozen.metadata.get(GRAPH_EXECUTION_METADATA)
    shape = frozen.metadata.get(GRAPH_RECOVERY_SHAPE_METADATA)
    # LangGraph 从固定点续跑时也会生成带同一执行证明的 fork checkpoint。
    if frozen.metadata.get("source") not in ("loop", "fork") or not isinstance(execution, str) or not isinstance(shape, str):
        raise CheckpointRecoveryRejectedError("原 checkpoint 缺少可验证的执行 Graph 与调度结构")
    try:
        fields = json.loads(execution)
        if not isinstance(fields, list) or len(fields) != 5 or fields[0] != admission.execution_id:
            raise ValueError("Graph checkpoint 与原 execution identity 不一致")
        binding = GraphBinding(*fields[1:])
        GRAPH_FACTORY_REGISTRY.resolve(binding)
    except (TypeError, ValueError, GraphBindingUnavailableError) as error:
        raise CheckpointRecoveryRejectedError(f"原 checkpoint 的 Graph 无法恢复: {error}") from error
    return binding, shape


def pending_tool_assistant(
    messages: object, *, extension_tools: tuple[str, ...] | frozenset[str] = RECOVERABLE_EXTENSION_TOOLS,
) -> AIMessage | None:
    """只接受整个冻结 batch 都可沿同一调用幂等恢复的 completed carrier。"""
    if not isinstance(messages, (list, MessageWindow)) or not messages or not isinstance(messages[-1], AIMessage):
        return None
    assistant = messages[-1]
    if not assistant.tool_calls or assistant.invalid_tool_calls:
        return None
    for call in assistant.tool_calls:
        name = call.get("name")
        arguments = call.get("args")
        if name == EXTENSION_TOOL_INVOKER_NAME:
            target = arguments.get("tool_name") if isinstance(arguments, dict) else None
            if not isinstance(target, str) or target not in extension_tools:
                return None
        elif name not in RECOVERABLE_DIRECT_TOOLS:
            return None
    return assistant


async def persisted_pending_tool_candidate(
    checkpointer: RolloutCheckpointSaver, admission: ExecutionAdmission,
) -> PendingToolCheckpoint | None:
    """编译前只读固定 checkpoint；执行 owner 再以公开 aget_state 判定 scheduler。"""
    latest = await checkpointer.aget_tuple(build_checkpoint_config(admission.thread_id))
    if latest is None:
        return None
    # 最新读取可以包含排队的 accepted root；固定 checkpoint 读取严格排除它们。
    frozen = await checkpointer.aget_tuple(latest.config)
    if frozen is None:
        raise RuntimeError("恢复预检的固定 checkpoint 已消失")
    messages = await acheckpoint_messages(checkpointer, frozen)
    writes = frozen.pending_writes or ()
    interrupts = ()
    if any(channel in {INTERRUPT, RESUME} for _, channel, _ in writes):
        # 只认原图的派发前审批节点。工具内部抛出的同形中断不能证明没有副作用。
        if (len(writes) != 1 or writes[0][1] != INTERRUPT or not messages
                or "branch:to:ToolConfirmationMiddleware.after_model" not in frozen.checkpoint["channel_values"]
                or not isinstance(messages[-1], AIMessage)):
            return None
        assistant = messages[-1]
        interrupts = writes[0][2]
        if not isinstance(interrupts, (list, tuple)) or not interrupts or not all(isinstance(i, Interrupt) for i in interrupts):
            return None
    else:
        assistant = pending_tool_assistant(messages)
    if assistant is None:
        return None
    candidate = await _registered_candidate(checkpointer, admission, assistant, frozen.config)
    if candidate is None:
        return None
    checkpoint_graph_recovery(frozen, admission)
    if interrupts:
        try:
            approvals = approval_actions(candidate.assistant, interrupts)
        except (ValueError, RuntimeError) as error:
            raise CheckpointRecoveryRejectedError("原检查点的审批无法核对工具调用身份") from error
        raise UndispatchedApproval(
            candidate.checkpoint_id, candidate.model_call.model_call_id,
            [action.tool_call_id for _, actions in approvals for action in actions],
        )
    return candidate


async def _registered_candidate(
    checkpointer: RolloutCheckpointSaver, admission: ExecutionAdmission,
    assistant: AIMessage, config: RunnableConfig,
) -> PendingToolCheckpoint | None:
    model_call_id = LangChainMessageCodec().model_call_id(assistant)
    if model_call_id is None:
        raise CheckpointRecoveryRejectedError("pending tools checkpoint 缺少 emitting ModelCall identity")
    if not isinstance(assistant.id, str) or not assistant.id:
        raise CheckpointRecoveryRejectedError("pending tools checkpoint 缺少稳定 carrier message_id")
    # codec 复用 typed projection_group 的完整成员验证；不按正文或最后一个 item 推测完成。
    try:
        carrier = tuple(LangChainMessageCodec().items_for_message(
            assistant, item_sequence=1, message_id=assistant.id,
            turn_id=admission.turn_id, execution_id=admission.execution_id,
            timestamp="1970-01-01T00:00:00+00:00", model_call_id=model_call_id,
        ))
        registered = await asyncio.to_thread(
            checkpointer.read_resumable_model_call, admission, model_call_id,
            carrier_items=carrier,
        )
    except (ItemSchemaError, RuntimeError) as error:
        raise CheckpointRecoveryRejectedError(f"原 pending tools 缺少完整 owner/carrier 证明: {error}") from error
    if registered is None:
        return None
    checkpoint_id = config.get("configurable", {}).get("checkpoint_id")
    if not isinstance(checkpoint_id, str) or not checkpoint_id:
        raise CheckpointRecoveryRejectedError("pending tools scheduler snapshot 缺少 checkpoint_id")
    model_call, assembly_id = registered
    return PendingToolCheckpoint(checkpoint_id, assistant, model_call, assembly_id)


async def pending_tool_checkpoint(
    agent: AgentEventSource,
    checkpointer: RolloutCheckpointSaver,
    admission: ExecutionAdmission,
    *, checkpoint_id: str | None = None,
) -> PendingToolCheckpoint | None:
    """沿原图的公开 scheduler snapshot 判定，绝不从历史推测可重跑节点。"""
    snapshot = await agent.aget_state(build_checkpoint_config(admission.thread_id, checkpoint_id=checkpoint_id))
    if snapshot.next != ("tools",) or any(task.interrupts or task.error for task in snapshot.tasks):
        return None
    # 已编译图以实际内置 factory 注册决定哪些扩展目标可恢复，同名自定义工具不继承该资格。
    registered_extensions = (agent.config or {}).get("metadata", {}).get(GRAPH_RECOVERY_EXTENSIONS_METADATA, ())
    assistant = pending_tool_assistant(snapshot.values.get("messages"), extension_tools=registered_extensions)
    if assistant is None:
        return None
    return await _registered_candidate(checkpointer, admission, assistant, snapshot.config)
