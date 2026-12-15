from __future__ import annotations

from types import MappingProxyType

from app.domain.tool_ids import SEND_CHANNEL_MESSAGE_TOOL_ID, BrowserToolId

_BROWSER_TOOL_FACTORIES = MappingProxyType({
    BrowserToolId.LIST_PAGE.value: "app.agents.tools.browser:create_list_browser_page_tool",
    BrowserToolId.CLOSE.value: "app.agents.tools.browser:create_close_browser_tool",
    BrowserToolId.OPEN_PAGE.value: "app.agents.tools.browser:create_open_browser_page_tool",
    BrowserToolId.READ_PAGE.value: "app.agents.tools.browser:create_read_page_tool",
    BrowserToolId.NAVIGATE_PAGE.value: "app.agents.tools.browser:create_navigate_page_tool",
    BrowserToolId.CLICK_ELEMENT.value: "app.agents.tools.browser:create_click_element_tool",
    BrowserToolId.TYPE_IN_PAGE.value: "app.agents.tools.browser:create_type_in_page_tool",
    BrowserToolId.HOVER_ELEMENT.value: "app.agents.tools.browser:create_hover_element_tool",
    BrowserToolId.DRAG_ELEMENT.value: "app.agents.tools.browser:create_drag_element_tool",
    BrowserToolId.HANDLE_DIALOG.value: "app.agents.tools.browser:create_handle_dialog_tool",
    BrowserToolId.SCREENSHOT_PAGE.value: "app.agents.tools.browser:create_screenshot_page_tool",
    BrowserToolId.RUN_PLAYWRIGHT_CODE.value: "app.agents.tools.browser:create_run_playwright_code_tool",
})

# 产品固定扩展，统一用工具策略管理，无需写入 tools.custom。
TEAM_TOOL_FACTORIES = MappingProxyType({
    "create_team": "app.agents.tools.team:create_team_tool",
    "list_my_teams": "app.agents.tools.team:create_list_my_teams_tool",
    "get_team_board": "app.agents.tools.team:create_get_team_board_tool",
    "create_team_member": "app.agents.tools.team:create_team_member_tool",
    "assign_team_task": "app.agents.tools.team:create_assign_team_task_tool",
    "update_team_task": "app.agents.tools.team:create_update_team_task_tool",
    "control_team_task": "app.agents.tools.team:create_control_team_task_tool",
    "send_message_to_team": "app.agents.tools.session_messaging:create_send_team_message_tool",
})


_BUILTIN_TOOL_FACTORIES = MappingProxyType(
    {
        SEND_CHANNEL_MESSAGE_TOOL_ID: "app.agents.tools.channel_messages:create_send_channel_message_tool",
        "connections.manage": "app.agents.tools.connections:create_connections_tool",
        "read_context": "app.agents.tools.session_history:create_read_context_tool",
        "search_context": "app.agents.tools.session_history:create_search_context_tool",
        "discover_workspaces": "app.agents.tools.resource_search:create_discover_workspaces_tool",
        "search_resources": "app.agents.tools.resource_search:create_search_resources_tool",
        "web_search": "app.agents.tools.web:create_web_search_tool",
        "fetch_webpage": "app.agents.tools.web:create_fetch_webpage_tool",
        "create_skill": "app.agents.tools.skill_creation:create_skill_tool",
        **_BROWSER_TOOL_FACTORIES,
        "test_tool_2": "app.agents.tools.testing:create_test_tool_2",
        "large_test_output": "app.agents.tools.testing:create_large_test_output_tool",
    }
)


def builtin_tool_ids() -> tuple[str, ...]:
    """返回按注册顺序排列的稳定内置工具 ID。"""
    return tuple(_BUILTIN_TOOL_FACTORIES)


def resolve_builtin_tool_factory(tool_id: str) -> str:
    """将稳定工具 ID 解析为当前版本的工厂实现。"""
    try:
        return _BUILTIN_TOOL_FACTORIES[tool_id]
    except KeyError as exc:
        supported = ", ".join(_BUILTIN_TOOL_FACTORIES)
        raise ValueError(
            f"未知内置工具 ID: {tool_id!r}；支持的 ID: {supported}"
        ) from exc


def builtin_tool_id_for_factory(factory_path: str) -> str | None:
    """返回当前工厂路径对应的稳定 ID；自定义工厂返回 None。"""
    for tool_id, registered_path in _BUILTIN_TOOL_FACTORIES.items():
        if registered_path == factory_path:
            return tool_id
    return None
