"""Gateway 插件清单与 Agent 注册共用的公开产品工具 ID；不包含工厂或执行策略。"""

from enum import StrEnum


class BrowserToolId(StrEnum):
    LIST_PAGE = "listBrowserPage"
    OPEN_PAGE = "openBrowserPage"
    CLOSE = "closeBrowser"
    READ_PAGE = "readPage"
    NAVIGATE_PAGE = "navigatePage"
    CLICK_ELEMENT = "clickElement"
    TYPE_IN_PAGE = "typeInPage"
    HOVER_ELEMENT = "hoverElement"
    DRAG_ELEMENT = "dragElement"
    HANDLE_DIALOG = "handleDialog"
    SCREENSHOT_PAGE = "screenshotPage"
    RUN_PLAYWRIGHT_CODE = "runPlaywrightCode"


SEND_CHANNEL_MESSAGE_TOOL_ID = "send_channel_message"


DEBUGGING_TOOL_NAMES = frozenset(
    {
        "list_debug_configurations",
        "list_debug_runs",
        "select_debug_run",
        "create_debug_configuration",
        "activate_debug_configuration",
        "delete_debug_configuration",
        "start_debugging",
        "stop_debugging",
        "step_over",
        "step_into",
        "step_out",
        "continue_execution",
        "pause_execution",
        "restart_debugging",
        "add_breakpoint",
        "add_logpoint",
        "remove_breakpoint",
        "clear_all_breakpoints",
        "list_breakpoints",
        "list_variable_names",
        "get_variables_values",
        "evaluate_expression",
    }
)
