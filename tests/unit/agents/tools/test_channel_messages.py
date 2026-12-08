"""通信 Skill 与发送工具的唯一参数合同。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

from app.agents.model_tool_schema import export_model_tool_json_schema
from app.agents.tools.channel_messages import (
    SendChannelMessageInput,
    create_send_channel_message_tool,
)


def test_skill_schema_matches_parameter_owner_and_directory_definition():
    skill = (Path.cwd() / "plugins/gateway-channels/skills/channel-communication/SKILL.md").read_text()
    documented, = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", skill, re.DOTALL)]
    assert documented == {"tool_name": "send_channel_message", "arguments_schema": SendChannelMessageInput.model_json_schema()}
    tool = create_send_channel_message_tool(MagicMock())
    assert set(export_model_tool_json_schema(tool)["properties"]) == {"text", "target"}
    assert "owner" not in tool.args and "operation_id" not in tool.args
