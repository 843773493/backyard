"""记忆工具在默认和显式审批策略下共用原调用的目标、版本及身份。"""

import json
import re
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from app.agents import tool_confirmation_middleware
from app.agents.model_tool_schema import (
    export_model_tool_json_schema,
    validate_model_tool_arguments,
)
from app.agents.tool_confirmation_middleware import ToolConfirmationMiddleware
from app.agents.tools.agent_memory import (
    create_extract_thread_memory_tool,
    create_manage_memory_tool,
    create_read_memory_tool,
    review_memory_write,
)
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.agent_memory import (
    MemoryMutation,
    MemoryRoute,
    MemoryTarget,
    MemoryWriteReceipt,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewayMemoryError,
)

_GATEWAY = "gateway_" + "a" * 32
_PERSONAL = {"gateway_id": _GATEWAY, "connection_id": "chosen"}
_WORKSPACE = {**_PERSONAL, "workspace_id": "00000000-0000-4000-8000-000000000001"}


@pytest.fixture
def memory_tools(communication_invocation, empty_workspace_scope):
    binding = communication_invocation.thread_binding
    admission = ExecutionAdmission(binding.session_id, binding.thread_id, "execution", "job", "call", "turn", "turn")
    owner = MutationIntentOwner(binding.session_id, binding.thread_id)
    service = AsyncMock()
    context = MagicMock(agent_id="memory", invocation_context=communication_invocation, agent_memory_service=service,
                        workspace_root=empty_workspace_scope[1])
    with session_thread_owner_scope(owner, langgraph_thread_id=binding.thread_id), execution_admission_scope(
        admission, langgraph_thread_id=binding.thread_id,
    ):
        yield context, service, create_read_memory_tool(context), create_manage_memory_tool(context)


def test_memory_skill_and_personal_target_round_trip(memory_tools):
    context, _, read, manage = memory_tools
    skill = Path("resources/skills/agent-memory/SKILL.md").read_text(encoding="utf-8")
    definitions = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", skill, re.DOTALL)]
    assert definitions == [{"tool_name": tool.name, "arguments_schema": export_model_tool_json_schema(tool)}
                           for tool in (create_extract_thread_memory_tool(context), read, manage)]
    arguments = validate_model_tool_arguments(read, {"target": _PERSONAL})
    assert arguments["target"] == _PERSONAL
    target = MemoryTarget.model_validate(arguments["target"])
    assert target.audience == "home" and MemoryTarget.model_validate_json(target.model_dump_json()) == target
    assert MemoryTarget.model_validate(_WORKSPACE).audience == "workspace"
    with pytest.raises(ValidationError):
        validate_model_tool_arguments(read, {"target": {**_PERSONAL, "workspace_id": None}})


@pytest.mark.parametrize("fields", [
    {"status": "committed", "memory_id": "entry"},
    {"status": "unknown", "version": 1},
    {"status": "committed", "memory_id": "entry", "version": True},
    {"status": "committed", "memory_id": "entry", "version": 1, "text": "旧正文"},
])
def test_receipt_cannot_return_text_or_unverified_version(fields):
    with pytest.raises(ValidationError):
        MemoryWriteReceipt.model_validate(fields)


async def test_read_single_entry_uses_exact_library_and_receipt_rejects_rerouting(memory_tools):
    _, service, read, _ = memory_tools
    for target in (_PERSONAL, _WORKSPACE):
        service.read_target.return_value = {"memory_id": "same", "target": target}
        assert (await read.ainvoke({"memory_id": "same", "target": target}))["target"] == target
        service.read_target.assert_awaited_with("same", MemoryTarget.model_validate(target))
    for arguments in ({"memory_id": "same"}, {"write_operation_id": "op", "target": _WORKSPACE},
                      {"write_operation_id": "op", "memory_id": "same"}):
        assert json.loads(await read.ainvoke(arguments))["status"] == "error"
    assert service.read_target.await_count == 2
    service.reconcile_write.assert_not_awaited()
    service.read_target.side_effect = GatewayMemoryError("deadline_exceeded", "connection", "request")
    error = json.loads(await read.ainvoke({"target": _PERSONAL}))
    assert (error["status"], error["reason"], error["stage"], error["request_id"]) == (
        "error", "deadline_exceeded", "connection", "request",
    )


def _state(context, arguments):
    invocation = context.invocation_context
    return {"messages": [AIMessage(content="", response_metadata={"model_call_id": invocation.require_model_call_id()},
                                   tool_calls=[{
                                       "type": "tool_call", "id": invocation.require_tool_call_id(),
                                       "name": "invoke_extension_tool",
                                       "args": {"tool_name": "manage_memory", "arguments": arguments},
                                   }])]}


@pytest.mark.parametrize("arguments", [
    {"action": "create", "text": "约定", "target": _PERSONAL},
    {"action": "create", "text": "约定", "audience": "home", "target": _WORKSPACE},
    {"action": "update", "memory_id": "same", "text": "更正", "target": _WORKSPACE},
    {"action": "delete", "memory_id": "same", "expected_version": 1},
])
async def test_invalid_target_or_version_never_reaches_approval_or_delivery(memory_tools, arguments):
    context, service, _, manage = memory_tools
    if arguments["action"] == "update":
        with pytest.raises(ValidationError, match="条目版本"):
            await manage.ainvoke(arguments)
    else:
        assert json.loads(await manage.ainvoke(arguments))["stage"] == "write"
    middleware = ToolConfirmationMiddleware(
        frozenset({"manage_memory"}), review_descriptions={"manage_memory": partial(review_memory_write, service, context.agent_id)},
    )
    result = await middleware.aafter_model(_state(context, arguments), MagicMock())
    [message] = result["messages"]
    assert message.status == "error" and json.loads(message.content)["stage"] == "approval"
    service.prepare_write.assert_not_awaited()
    service.manage.assert_not_awaited()


@pytest.mark.parametrize("arguments", [
    {"action": "create", "text": "约定", "audience": "home"},
    {"action": "update", "memory_id": "same", "text": "更正", "expected_version": 7, "target": _PERSONAL},
])
async def test_only_explicit_policy_reviews_the_original_write(memory_tools, monkeypatch, arguments):
    context, service, _, manage = memory_tools
    descriptions = {"manage_memory": partial(review_memory_write, service, context.agent_id)}
    default = ToolConfirmationMiddleware(frozenset(), review_descriptions=descriptions)
    await default.aafter_model(_state(context, arguments), MagicMock())
    service.prepare_write.assert_not_awaited()
    middleware = ToolConfirmationMiddleware(frozenset({"manage_memory"}), review_descriptions=descriptions)
    service.prepare_write.return_value = ("input", MemoryRoute(
        target=MemoryTarget.model_validate(_PERSONAL), entry_gateway_id="gateway_" + "b" * 32, registration_id="c" * 32,
    ))
    service.manage.return_value = {"status": "committed", "memory_id": "same", "version": 8}
    captured = {}

    def approve(request):
        captured.update(request)
        return {"decisions": [{"type": "approve"}]}

    monkeypatch.setattr(tool_confirmation_middleware, "interrupt", approve)
    await middleware.aafter_model(_state(context, arguments), MagicMock())
    [action] = captured["action_requests"]
    assert captured["review_configs"][0]["allowed_decisions"] == ["approve", "reject"]
    assert action["args"] == arguments
    assert json.loads(action["description"]) == {**arguments, "target": _PERSONAL, "audience": "home"}
    normalized = validate_model_tool_arguments(manage, arguments)
    assert (await manage.ainvoke(normalized))["status"] == "committed"
    submitted = service.manage.await_args.kwargs
    assert submitted["operation_id"] == service.prepare_write.await_args.kwargs["operation_id"]
    assert submitted["payload"] == MemoryMutation.model_validate({k: v for k, v in arguments.items() if k != "target"})
    assert submitted["target"] == (MemoryTarget.model_validate(_PERSONAL) if "target" in arguments else None)
    service.manage.assert_awaited_once()
