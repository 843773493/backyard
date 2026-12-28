"""原工具 checkpoint 的完整 carrier 与公开 scheduler 恢复边界。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.serde.types import INTERRUPT, RESUME
from langgraph.types import Interrupt

from app.agents.checkpoint_recovery import (
    GRAPH_EXECUTION_METADATA,
    GRAPH_RECOVERY_SHAPE_METADATA,
    CheckpointRecoveryRejectedError,
    UndispatchedApproval,
    graph_execution_metadata,
    pending_tool_assistant,
    pending_tool_checkpoint,
    persisted_pending_tool_candidate,
)
from app.agents.graph_binding import DEEP_AGENT_GRAPH_BINDING
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.runtime import ModelCallRecord
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)


@pytest.fixture
def recovery_case():
    admission = ExecutionAdmission("session", "thread", "execution", "job", "admission", "turn", "turn")
    codec = LangChainMessageCodec()
    raw = AIMessage(content="执行冻结通信。", id="carrier", response_metadata={"model_call_id": "model"}, tool_calls=[
        {"id": f"call-{index}", "name": name, "args": {}, "type": "tool_call"}
        for index, name in enumerate(("send_message_to_thread", "wait_for_thread"), start=1)
    ])
    items = tuple(codec.items_for_message(raw, item_sequence=1, message_id="carrier", turn_id="turn", execution_id="execution", timestamp="2026-10-09T00:00:00+00:00", model_call_id="model"))
    assistant = codec.from_dict(codec.project_message(items))
    assert isinstance(assistant, AIMessage)
    model = ModelCallRecord("session", "thread", "model", "execution", 1, "fixture")
    config = {"configurable": {"thread_id": "thread", "checkpoint_id": "checkpoint"}}
    reads = []
    approval_edits = {}
    metadata = {
        "source": "loop",
        GRAPH_EXECUTION_METADATA: graph_execution_metadata(admission, DEEP_AGENT_GRAPH_BINDING),
        GRAPH_RECOVERY_SHAPE_METADATA: "sha256:" + "1" * 64,
    }

    class Checkpointer:
        registered = (model, "assembly")
        pending_writes = ()

        def __init__(self):
            self.channels = {}

        def read_resumable_model_call(self, owner, model_call_id, *, carrier_items):
            reads.append((owner, model_call_id, carrier_items))
            return self.registered

        async def aget_tuple(self, query):
            messages = [assistant] if query["configurable"].get("checkpoint_id") else [assistant, HumanMessage("队列中的新输入")]
            return SimpleNamespace(config=config, metadata=metadata, pending_writes=self.pending_writes, checkpoint={
                "channel_values": {"messages": messages, "tool_approval_edits": approval_edits, **self.channels},
                "channel_versions": {"messages": "1"},
            })

    class Agent:
        config = None
        snapshot = SimpleNamespace(next=("tools",), tasks=(), values={"messages": [assistant]}, config=config)

        async def aget_state(self, _config):
            return self.snapshot

    return SimpleNamespace(admission=admission, assistant=assistant, items=items, checkpointer=Checkpointer(),
                           agent=Agent(), reads=reads, metadata=metadata, approval_edits=approval_edits)


@pytest.fixture
def interrupted_approval(recovery_case):
    # 只有原模型批次的第一项命中旧策略，另一项不得借用未派发结论。
    interrupt = Interrupt({
        "action_requests": [{"name": "send_message_to_thread", "args": {}}],
        "review_configs": [{"action_name": "send_message_to_thread", "allowed_decisions": ["approve"]}],
    }, id="pending")
    recovery_case.checkpointer.pending_writes = (("task", INTERRUPT, [interrupt]),)
    recovery_case.checkpointer.channels = {"branch:to:ToolConfirmationMiddleware.after_model": None}
    return recovery_case


async def test_old_approval_is_not_a_resumable_communication_checkpoint(interrupted_approval):
    case = interrupted_approval
    with pytest.raises(UndispatchedApproval) as caught:
        await persisted_pending_tool_candidate(case.checkpointer, case.admission)
    assert caught.value.evidence == {
        "checkpoint_id": "checkpoint", "model_call_id": "model", "tool_call_ids": ["call-1"],
    }
    assert len(case.reads) == 1


@pytest.mark.parametrize("mode", ["resume", "committed", "missing", "fork", "different_action", "inside_tool"])
async def test_unverified_interrupt_neither_dispatches_nor_proves_non_execution(interrupted_approval, mode):
    case = interrupted_approval
    if mode == "resume":
        case.checkpointer.pending_writes += (("task", RESUME, [{"decisions": [{"type": "approve"}]}]),)
    elif mode == "committed":
        case.checkpointer.pending_writes += (("task", "messages", [HumanMessage("其它节点已执行")]),)
    elif mode == "missing":
        case.checkpointer.registered = None
    elif mode == "inside_tool":
        case.checkpointer.channels = {"branch:to:tools": None}
    elif mode == "fork":
        case.metadata["source"] = "fork"
        case.admission = replace(case.admission, execution_id="fork-execution")
    else:
        case.assistant.tool_calls[0]["args"] = {"content": "另一次发送"}
    if mode in {"fork", "different_action"}:
        with pytest.raises(CheckpointRecoveryRejectedError) as caught:
            await persisted_pending_tool_candidate(case.checkpointer, case.admission)
        assert not isinstance(caught.value, UndispatchedApproval)
    else:
        assert await persisted_pending_tool_candidate(case.checkpointer, case.admission) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,reason", [
    ("missing", "缺少可验证"),
    ("synthetic", "缺少可验证"),
    ("different_execution", "identity 不一致"),
    ("unavailable_revision", "graph revision 不匹配"),
    ("approval_edit", "经过审批编辑"),
])
async def test_pending_tool_requires_original_execution_graph(recovery_case, mode, reason):
    case = recovery_case
    if mode == "missing":
        case.metadata.pop(GRAPH_EXECUTION_METADATA)
    elif mode == "synthetic":
        case.metadata["source"] = "user_message_checkpoint"
    elif mode == "different_execution":
        case.metadata[GRAPH_EXECUTION_METADATA] = graph_execution_metadata(
            replace(case.admission, execution_id="other-execution"), DEEP_AGENT_GRAPH_BINDING,
        )
    elif mode == "unavailable_revision":
        case.metadata[GRAPH_EXECUTION_METADATA] = graph_execution_metadata(
            case.admission, replace(DEEP_AGENT_GRAPH_BINDING, graph_revision=DEEP_AGENT_GRAPH_BINDING.graph_revision + 1),
        )
    else:
        case.approval_edits["call-1"] = {"id": "call-1", "name": "exec_command", "args": {}}
    with pytest.raises(CheckpointRecoveryRejectedError, match=reason):
        await persisted_pending_tool_candidate(case.checkpointer, case.admission)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["loop", "fork"])
async def test_candidate_excludes_queued_root_and_preserves_complete_group(recovery_case, source):
    case = recovery_case
    case.metadata["source"] = source
    pending = await persisted_pending_tool_candidate(case.checkpointer, case.admission)
    assert pending.checkpoint_id == "checkpoint"
    assert pending.assistant == case.assistant
    owner, model_call_id, members = case.reads[0]
    assert owner == case.admission and model_call_id == "model"
    assert [(item.item_id, item.content_hash, item.projection_group) for item in members] == [
        (item.item_id, item.content_hash, item.projection_group) for item in case.items
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("nodes", [(), ("model",), ("tools", "model")])
async def test_only_public_tools_scheduler_can_continue(recovery_case, nodes):
    case = recovery_case
    case.agent.snapshot.next = nodes
    assert await pending_tool_checkpoint(case.agent, case.checkpointer, case.admission) is None
    assert not case.reads


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupts,error", [((), "失败"), (("显式暂停",), None)])
async def test_scheduler_failure_or_interrupt_is_not_auto_resume(recovery_case, interrupts, error):
    case = recovery_case
    case.agent.snapshot.tasks = (SimpleNamespace(interrupts=interrupts, error=error),)
    assert await pending_tool_checkpoint(case.agent, case.checkpointer, case.admission) is None
    assert not case.reads


@pytest.mark.parametrize("name,args", [
    ("run_command", {}),
    ("read_context", {}),
    ("invoke_extension_tool", {"tool_name": "write_file", "arguments": {}}),
    ("invoke_extension_tool", {"tool_name": ["read_context"], "arguments": {}}),
])
def test_one_unknown_effect_rejects_the_whole_batch(recovery_case, name, args):
    assistant = recovery_case.assistant.model_copy(deep=True)
    assistant.tool_calls.append({"id": "unsafe", "name": name, "args": args, "type": "tool_call"})
    assert pending_tool_assistant([assistant]) is None


@pytest.mark.asyncio
async def test_compiled_graph_cannot_resume_same_named_custom_extension(recovery_case):
    case = recovery_case
    case.assistant.tool_calls.append({"id": "read", "name": "invoke_extension_tool",
        "args": {"tool_name": "read_context", "arguments": {}}, "type": "tool_call"})
    assert pending_tool_assistant([case.assistant]) is case.assistant
    assert await pending_tool_checkpoint(case.agent, case.checkpointer, case.admission) is None
    assert not case.reads


@pytest.mark.asyncio
async def test_terminal_or_uncommitted_carrier_is_not_recovered(recovery_case):
    case = recovery_case
    case.checkpointer.registered = None
    assert await pending_tool_checkpoint(case.agent, case.checkpointer, case.admission) is None


def test_channel_send_uses_the_original_idempotent_tool_recovery(recovery_case):
    assistant = recovery_case.assistant.model_copy(deep=True)
    assistant.tool_calls.append({"id": "channel", "name": "invoke_extension_tool",
        "args": {"tool_name": "send_channel_message", "arguments": {"text": "进展"}}, "type": "tool_call"})
    assert pending_tool_assistant([assistant]) is assistant
