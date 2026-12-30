"""客户端操作只接受当前视图的控件引用，旧动作不能转换成界面权限。"""
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from app.agents.builtin_tool_registry import resolve_builtin_tool_factory
from app.agents.custom_tools import load_custom_tool_factory
from app.agents.tools.connections import create_connections_tool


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
    assert "未获" in await tool.ainvoke({"action": "open", "page": "connections"})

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
