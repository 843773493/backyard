"""对话只能请求原窗口执行有限操作，不能注入目标、授权或获得自由内容。"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from app.agents.builtin_tool_registry import resolve_builtin_tool_factory
from app.agents.custom_tools import load_custom_tool_factory
from app.agents.tools import workspace_management
from app.services.infrastructure.client_actions import CLIENT_ACTION_KINDS


@pytest.fixture
def management(monkeypatch):
    context = MagicMock()
    service = context.settings_session.service
    service.resolve_agent_tool_policy.return_value.enabled_extension_names = {"workspace_management"}
    policy = service.get_tool_policy_resolver.return_value.resolve.return_value
    policy.execution_enabled = True
    send = AsyncMock(return_value={"state": "opened"})
    monkeypatch.setattr(workspace_management, "request_client_action", send)
    factory = load_custom_tool_factory(resolve_builtin_tool_factory("workspace_management"))
    return factory(context), policy, send


async def test_workspace_management_skill_contract_and_permissions(management):
    tool, policy, send = management
    assert tool.name in CLIENT_ACTION_KINDS
    skill = Path("resources/skills/workspace-management/SKILL.md").read_text()
    spec = json.loads(skill.split("```json\n")[1].split("\n```")[0])
    assert spec == {"tool_name": tool.name, "arguments_schema": tool.get_input_schema().model_json_schema()}
    with pytest.raises(ValidationError):
        await tool.ainvoke({"action": "gateway_settings", "gateway_id": "forged", "approved": True})
    policy.execution_enabled = False
    assert "无权" in await tool.ainvoke({"action": "gateway_settings"})
    send.assert_not_awaited()
    policy.execution_enabled = True
    assert await tool.ainvoke({"action": "gateway_connections"}) == {"state": "opened"}
    send.assert_awaited_once_with(tool.name, {"action": "gateway_connections"})


async def test_sync_receipt_reports_partial_result_and_rejects_private_content(management):
    tool, _, send = management
    receipt = {"state": "active", "operation_id": "1184d6bd-593c-4a20-baad-603631c23cf7",
               "saved": True, "imported": True, "scope": "backend", "fanout": "fanout_partial",
               "credentials_missing": 1, "restart_required": False}
    send.return_value = receipt
    assert await tool.ainvoke({"action": "sync_providers"}) == receipt
    send.return_value = {**receipt, "jsonc": "PRIVATE_MARKER"}
    error = await tool.ainvoke({"action": "sync_providers"})
    assert "结果未知" in error and "PRIVATE_MARKER" not in error
