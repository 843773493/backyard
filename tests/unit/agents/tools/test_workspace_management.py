"""客户端操作只接受当前视图的控件引用，旧动作不能转换成界面权限。"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.agents.builtin_tool_registry import resolve_builtin_tool_factory
from app.agents.custom_tools import load_custom_tool_factory
from app.agents.tool_result_text import ToolPolicyDenied
from app.agents.tools.connections import create_connections_tool
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.session_thread_context import session_thread_owner_scope
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.client_actions import existing_window_request


@pytest.fixture
def management():
    context = MagicMock()
    policy = context.settings_session.permissions.return_value.__enter__.return_value
    factory = load_custom_tool_factory(resolve_builtin_tool_factory("workbench_ui"))
    return factory(context), policy


@pytest.mark.parametrize("retired", ["workspace_management", "workbench_settings"])
def test_retired_tools_have_no_alias(retired):
    with pytest.raises(ValueError, match="未知内置工具"):
        resolve_builtin_tool_factory(retired)


@pytest.mark.parametrize("arguments", [
    {"action": "gateway_settings"}, {"action": "open", "page": "plugins", "approved": True},
    {"action": "click", "view_ref": "1" * 32, "selector": "button"},
    {"action": "fill", "view_ref": "1" * 32, "control_ref": "2" * 32},
    {"action": "close", "view_ref": "1" * 32, "client_ref": "2" * 32},
])
async def test_workbench_rejects_invalid_controls(management, arguments):
    tool, policy = management
    with pytest.raises(ValidationError):
        await tool.ainvoke(arguments)
    policy.return_value = False
    with pytest.raises(ToolPolicyDenied, match="workbench_ui"):
        await tool.ainvoke({"action": "open", "page": "connections"})


def test_existing_view_requires_explicit_original_first_line():
    ref = "b" * 32
    directive = f"/workbench existing {ref}"
    assert existing_window_request(directive + "\r\n查看插件") == ref
    assert existing_window_request("引用任务内容\n" + directive) is None
    assert existing_window_request(directive + " 或其他窗口") is None


@pytest.mark.parametrize("fault", ["cancel", "replace", "switch", "revoke"])
async def test_existing_view_rechecks_after_task_lookup(fault):
    admission = ExecutionAdmission("session", "thread", "execution", "job", "admission", "turn", "turn")
    scope = TurnExecutionScope("test", admission=admission)
    child = scope.child("invocation")
    token = set_current_turn_execution_scope(child)
    gateway = set_current_gateway_id("gateway_" + "a" * 32)
    context = MagicMock()
    ref = "b" * 32
    request = context.settings_session.service.gateway_requests.request = AsyncMock()
    current = context.job_service.active_execution_input
    current.return_value = ("task", "run")
    allowed = context.settings_session.permissions.return_value.__enter__.return_value
    allowed.return_value = True
    context.invocation_context.require_operation_id.return_value = "op"
    tool = load_custom_tool_factory(resolve_builtin_tool_factory("workbench_ui"))(context)

    loop = asyncio.get_running_loop()

    def instructions(task, run):
        assert (task, run) == ("task", "run")
        if fault == "cancel":
            asyncio.run_coroutine_threadsafe(child.cancel("interrupted"), loop).result(timeout=2)
        elif fault == "replace":
            current.side_effect = PermissionError("执行已替换")
        elif fault == "switch":
            current.return_value = ("task", "other-run")
        elif fault == "revoke":
            allowed.return_value = False
        return f"/workbench existing {ref}"

    context.task_instructions = instructions
    try:
        with (
            session_thread_owner_scope(MutationIntentOwner("session", "thread"), langgraph_thread_id="thread"),
            execution_admission_scope(admission, langgraph_thread_id="thread"),
        ):
            arguments = {"action": "open", "mode": "existing", "page": "plugins", "client_ref": ref}
            if fault in {"replace", "switch"}:
                result = await tool.ainvoke(arguments)
                assert result["state"] == "denied" and result["reason"] == "execution_not_authorized"
            else:
                with pytest.raises(ScopeCancelledError if fault == "cancel" else ToolPolicyDenied):
                    await tool.ainvoke(arguments)
            request.assert_not_awaited()
    finally:
        reset_current_gateway_id(gateway)
        reset_current_turn_execution_scope(token)
        await scope.close()


@pytest.mark.parametrize("legacy", [{"persistent": True}, {"persistent": False}, {"action": "retain"},
                                    {"action": "enable"}, {"action": "disable"}, {"definition": {
                                        "transport": "streamable_http", "url": "https://example.invalid", "enabled": True,
                                    }}])
async def test_temporary_connection_tool_rejects_retired_parameters(legacy):
    context = MagicMock()
    tool = create_connections_tool(context)
    with pytest.raises(ValidationError):
        await tool.ainvoke({"request": {"operation": "preview", "action": "register", **legacy}})
    assert not context.mcp_connection_service.method_calls
