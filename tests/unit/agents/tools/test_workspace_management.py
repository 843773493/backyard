"""对话只能请求原窗口执行有限操作，不能注入目标、授权或获得自由内容。"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from app.agents.builtin_tool_registry import resolve_builtin_tool_factory
from app.agents.custom_tools import load_custom_tool_factory


@pytest.fixture
def management():
    context = MagicMock()
    policy = context.settings_session.permissions.return_value.__enter__.return_value
    factory = load_custom_tool_factory(resolve_builtin_tool_factory("workspace_management"))
    return factory(context), policy


async def test_workspace_management_skill_contract_and_permissions(management):
    tool, policy = management
    skill = Path("resources/skills/workspace-management/SKILL.md").read_text()
    spec = json.loads(skill.split("```json\n")[1].split("\n```")[0])
    assert spec == {"tool_name": tool.name, "arguments_schema": tool.get_input_schema().model_json_schema()}
    with pytest.raises(ValidationError):
        await tool.ainvoke({"action": "gateway_settings", "gateway_id": "forged", "approved": True})
    policy.return_value = False
    assert "无权" in await tool.ainvoke({"action": "gateway_settings"})
    policy.return_value = True
    for action in spec["arguments_schema"]["properties"]["action"]["enum"]:
        result = await tool.ainvoke({"action": action})
        assert result["state"] == "unavailable" and "本人" in result["reason"]
        assert "从其他位置同步" in result["entry"] if action.startswith("sync_") else result["entry"]
