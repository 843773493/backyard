"""send schema 和软件 invocation 绑定；ledger/Job 行为由对应 owner 验证。"""

from __future__ import annotations

import pytest
from langchain_core.tools import ToolException
from pydantic import ValidationError

from app.agents.model_tool_schema import filter_tool_event_injected_arguments
from app.agents.tools.session_messaging import create_send_message_to_thread_tool
from app.core.execution_admission_context import execution_admission_scope
from app.core.resource_uri import thread_resource_uri
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.communication import CommunicationReceipt
from app.services.business.communication.addresses import GlobalThreadAddress
from app.services.business.communication.errors import CommunicationContractError
from tests.support.communication.probe import (
    SOURCE_SESSION,
    SOURCE_THREAD,
    TARGET_SESSION,
    TARGET_THREAD,
    WORKSPACE_ID,
)


@pytest.fixture
def send_tool(communication_probe, communication_invocation):
    communication_probe.send_receipt = CommunicationReceipt(
        communication_id="comm_" + "1" * 32,
        source=GlobalThreadAddress("gateway_source", WORKSPACE_ID, SOURCE_SESSION, SOURCE_THREAD),
        target=GlobalThreadAddress("gateway_target", WORKSPACE_ID, TARGET_SESSION, TARGET_THREAD),
        payload_hash="1" * 64, admission_id="admission_" + "2" * 64,
        accepted_at="2026-10-07T00:00:00+00:00",
    )
    admission = ExecutionAdmission(
        session_id=SOURCE_SESSION, thread_id=SOURCE_THREAD, execution_id="exec_source",
        job_id="job_source", admission_idempotency_key="admission_source", execution_origin="internal", turn_id=None,
    )
    with (
        session_thread_owner_scope(MutationIntentOwner(SOURCE_SESSION, SOURCE_THREAD), langgraph_thread_id=SOURCE_THREAD),
        execution_admission_scope(admission, langgraph_thread_id=SOURCE_THREAD),
    ):
        yield create_send_message_to_thread_tool(SOURCE_SESSION, communication_service=communication_probe, invocation_context=communication_invocation)


async def test_send_returns_durable_acceptance_and_software_identity(send_tool, communication_probe):
    result = await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "数据"})
    assert result["state"] == "target_accepted"
    assert "job_id" not in result
    operation, call = communication_probe.calls[0]
    assert operation == "send"
    assert call["thread_id"] == SOURCE_THREAD
    assert call["send_operation_id"].startswith("cop_")
    assert call["payload"].content == "数据"
    assert call["directed"].mode == "steer"
    assert call["directed"].execution_id is None
    assert call["directed"].source_execution_id == "exec_source"
    await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "数据"})
    assert communication_probe.calls[1][1]["send_operation_id"] == call["send_operation_id"]


def test_model_schema_contains_only_business_parameters(send_tool):
    fields = send_tool.args_schema.model_json_schema()["properties"]
    assert set(fields) == {
        "target_thread_id", "target_thread_uri", "team_id", "content", "kind", "reply_to_communication_id",
        "queue_dispatch_policy", "delivery", "execution_id",
    }
    assert send_tool.args_schema.model_json_schema()["additionalProperties"] is False


async def test_send_forwards_uri_and_rejects_missing_or_ambiguous_selector(send_tool, communication_probe):
    uri = thread_resource_uri(WORKSPACE_ID, TARGET_SESSION, TARGET_THREAD, gateway_authority="gateway_" + "2" * 32)
    for selector in ({}, {"target_thread_id": TARGET_THREAD, "target_thread_uri": uri}):
        with pytest.raises(ToolException, match="二选一"):
            await send_tool.ainvoke({**selector, "content": "数据"})
    assert not communication_probe.calls
    await send_tool.ainvoke({"target_thread_uri": uri, "content": "数据"})
    call = communication_probe.calls[0][1]
    assert call["target_thread_id"] is None and call["target_thread_uri"] == uri


async def test_send_forwards_explicit_team_scope_to_the_same_owner(send_tool, communication_probe):
    team_id = "team_" + "1" * 32
    await send_tool.ainvoke({
        "target_thread_id": TARGET_THREAD, "content": "团队消息", "team_id": team_id, "delivery": "queue",
    })
    operation, call = communication_probe.calls[0]
    assert operation == "send"
    assert call["team_id"] == team_id
    assert call["target_thread_id"] == TARGET_THREAD


@pytest.mark.parametrize("field", ["team_state", "team_task", "goal_state"])
async def test_send_rejects_foreign_business_state_before_transport(send_tool, communication_probe, field):
    arguments = {"target_thread_id": TARGET_THREAD, "content": "数据", field: {"status": "completed"}}
    assert filter_tool_event_injected_arguments(send_tool, arguments) == arguments
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        await send_tool.ainvoke(arguments)
    assert communication_probe.calls == []


@pytest.mark.parametrize("policy", ["after_execution", "after_execution_interrupt"])
async def test_queue_dispatch_policy_reaches_single_communication_owner(send_tool, communication_probe, policy):
    with pytest.raises(ToolException, match="只有显式 queue"):
        await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "数据", "queue_dispatch_policy": policy})
    await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "数据", "delivery": "queue", "queue_dispatch_policy": policy})
    assert communication_probe.calls[0][1]["payload"].queue_dispatch_policy == policy


async def test_question_and_reply_keep_directional_correlation(send_tool, communication_probe):
    result = await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "确认？", "kind": "question"})
    assert result["reply_required"] is True
    await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "确认", "kind": "reply", "reply_to_communication_id": "comm_" + "3" * 32})
    assert communication_probe.calls[-1][1]["payload"].reply_to_communication_id == "comm_" + "3" * 32


async def test_reply_requires_correlation_before_transport(send_tool, communication_probe):
    with pytest.raises(ToolException, match="reply_to_communication_id"):
        await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "确认", "kind": "reply"})
    assert communication_probe.calls == []


@pytest.mark.parametrize("error", [
    ValueError("target_thread_uri 必须精确指向一个 Thread"),
    CommunicationContractError("communication-preimage-conflict", "重试不得改变目标"),
])
async def test_rejected_send_returns_recoverable_tool_error(send_tool, communication_probe, error):
    communication_probe.error = error
    tool = send_tool.model_copy(update={"handle_tool_error": True})
    result = await tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "数据"})
    assert result == str(error)


async def test_send_propagates_explicit_owner_failure(send_tool, communication_probe):
    communication_probe.error = RuntimeError("communication-preimage-conflict")
    with pytest.raises(RuntimeError, match="preimage-conflict"):
        await send_tool.ainvoke({"target_thread_id": TARGET_THREAD, "content": "冲突"})
