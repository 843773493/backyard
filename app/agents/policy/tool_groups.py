from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.agents.builtin_tool_registry import TEAM_TOOL_FACTORIES
from app.domain.tool_ids import DEBUGGING_TOOL_NAMES

if TYPE_CHECKING:
    from app.agents.policy.custom_tool_spec import ParsedCustomToolSpec


@dataclass(frozen=True, slots=True)
class ToolGroupDefinition:
    group_id: str
    group_name: str
    kind: str

    def as_catalog_fields(self) -> dict[str, str]:
        return {
            "group_id": self.group_id,
            "group_name": self.group_name,
            "kind": self.kind,
        }


DEFAULT_TOOL_GROUP = ToolGroupDefinition(
    group_id="default",
    group_name="默认工具",
    kind="default",
)
AGENT_COLLABORATION_TOOL_GROUP = ToolGroupDefinition(
    group_id="agent-collaboration",
    group_name="默认工具 · Agent Collaboration",
    kind="collaboration",
)
TEAM_TOOL_GROUP = ToolGroupDefinition(
    group_id="team",
    group_name="扩展工具 · 团队协作",
    kind="extension",
)
DEBUGGING_TOOL_GROUP = ToolGroupDefinition(
    group_id="debugging",
    group_name="扩展工具 · Source Debugging",
    kind="debugging",
)
TERMINAL_EXTENSION_TOOL_IDS = ("list_terminal_sessions", "kill_terminal")
TERMINAL_TOOL_NAMES = frozenset(("exec_command", "write_stdin", *TERMINAL_EXTENSION_TOOL_IDS))

DIRECT_AGENT_COLLABORATION_TOOL_NAMES = frozenset(
    {
        "send_message_to_session",
        "inspect_thread_activity",
        "withdraw_thread_message",
        "wait_for_session",
        "task",
    }
)
AGENT_COLLABORATION_EXTENSION_TOOL_NAMES = frozenset(
    {
        "read_context",
        "search_context",
    }
)
AGENT_COLLABORATION_TOOL_NAMES = (
    DIRECT_AGENT_COLLABORATION_TOOL_NAMES
    | AGENT_COLLABORATION_EXTENSION_TOOL_NAMES
)


def catalog_group_for_tool(tool_name: str) -> ToolGroupDefinition:
    if tool_name in TEAM_TOOL_FACTORIES:
        return TEAM_TOOL_GROUP
    if tool_name in DEBUGGING_TOOL_NAMES:
        return DEBUGGING_TOOL_GROUP
    if tool_name in AGENT_COLLABORATION_TOOL_NAMES:
        return AGENT_COLLABORATION_TOOL_GROUP
    return DEFAULT_TOOL_GROUP


def catalog_group_for_custom_tool(spec: ParsedCustomToolSpec) -> ToolGroupDefinition:
    """声明的扩展工具沿用具名业务分组，其余按工厂模块归组。"""
    group = catalog_group_for_tool(spec.name)
    if group != DEFAULT_TOOL_GROUP:
        return group
    module_name = spec.factory_path.split(":", 1)[0].rsplit(".", 1)[-1]
    return ToolGroupDefinition(
        group_id=f"extension:{module_name}",
        group_name=f"扩展工具 · {module_name}",
        kind="extension",
    )
