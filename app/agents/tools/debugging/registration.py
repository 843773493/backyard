from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from langchain_core.tools import BaseTool, StructuredTool

from .contracts import (
    BreakpointInput,
    CreateDebugConfigurationInput,
    DebugConfigurationIdInput,
    EvaluateExpressionInput,
    LogpointInput,
    RemoveBreakpointInput,
    SelectDebugRunInput,
    StartDebuggingInput,
    VariableNamesInput,
    VariableValuesInput,
    _NoArgumentInput,
    _StrictDebugInput,
)

if TYPE_CHECKING:
    from .factory import DebuggingToolFactory


@dataclass(frozen=True, slots=True)
class _ToolRegistration:
    description: str
    input_model: type[_StrictDebugInput]
    action_name: str


_TOOL_REGISTRATIONS: dict[str, _ToolRegistration] = {
    "list_debug_configurations": _ToolRegistration(
        description="列出当前 Thread 的 BoxTeam 原生调试方案、活动方案和断点，不查询已附加的工作区运行。",
        input_model=_NoArgumentInput,
        action_name="list_debug_configurations",
    ),
    "list_debug_runs": _ToolRegistration(
        description="发现当前 Thread 和本工作区有权附加的 Node 调试运行；不启动或改变运行。",
        input_model=_NoArgumentInput,
        action_name="list_debug_runs",
    ),
    "select_debug_run": _ToolRegistration(
        description="附加到已列出的精确调试运行；传 null 仅解除附加。不会启动、终止或转移控制权。",
        input_model=SelectDebugRunInput,
        action_name="select_debug_run",
    ),
    "create_debug_configuration": _ToolRegistration(
        description=(
            "保存并激活当前 Thread 的 BoxTeam 原生调试配置，不启动程序，不写 .vscode/launch.json。"
            "已有匹配方案时复用；已附加时先显式解除附加。"
        ),
        input_model=CreateDebugConfigurationInput,
        action_name="create_debug_configuration",
    ),
    "activate_debug_configuration": _ToolRegistration(
        description="在未附加且 Thread 无活动运行时激活另一套 Thread 调试方案，不启动程序。",
        input_model=DebugConfigurationIdInput,
        action_name="activate_debug_configuration",
    ),
    "delete_debug_configuration": _ToolRegistration(
        description="删除当前 Thread 中不再需要的调试方案，不修改工作区方案。",
        input_model=DebugConfigurationIdInput,
        action_name="delete_debug_configuration",
    ),
    "start_debugging": _ToolRegistration(
        description=(
            "启动当前 Thread 的 JavaScript 调试；只想保存配置请用 create_debug_configuration。"
            "已附加时须先显式解除附加；已有方案时以其保存的入口、参数、profile 和断点为准。"
            "返回后先检查 state.status；启动结果还会列出 invalid_breakpoints，但失效断点不会阻止其他代码运行。"
        ),
        input_model=StartDebuggingInput,
        action_name="start_debugging",
    ),
    "stop_debugging": _ToolRegistration(
        description="停止共享的目标源码调试会话；人类和 Agent 不需要先交接控制权。",
        input_model=_NoArgumentInput,
        action_name="stop_debugging",
    ),
    "step_over": _ToolRegistration(
        description="仅在 state.status=paused 时执行一步并跳过函数调用；以返回的实际 state 为准。",
        input_model=_NoArgumentInput,
        action_name="step_over",
    ),
    "step_into": _ToolRegistration(
        description="仅在 state.status=paused 时执行一步并进入函数调用；以返回的实际 state 为准。",
        input_model=_NoArgumentInput,
        action_name="step_into",
    ),
    "step_out": _ToolRegistration(
        description="仅在 state.status=paused 时执行一步并跳出当前函数；以返回的实际 state 为准。",
        input_model=_NoArgumentInput,
        action_name="step_out",
    ),
    "continue_execution": _ToolRegistration(
        description="继续共享的目标进程直到下一个真实断点或程序结束；源码变化导致的失效断点不会阻止继续。",
        input_model=_NoArgumentInput,
        action_name="continue_execution",
    ),
    "pause_execution": _ToolRegistration(
        description="请求暂停共享的目标进程；人类可能已经先暂停或继续，以返回的真实 state 为准。",
        input_model=_NoArgumentInput,
        action_name="pause_execution",
    ),
    "restart_debugging": _ToolRegistration(
        description="按 Thread 活动方案重启目标程序，不支持重启已附加的运行；失效断点需显式重新设置。",
        input_model=_NoArgumentInput,
        action_name="restart_debugging",
    ),
    "add_breakpoint": _ToolRegistration(
        description="在当前源码行添加普通、条件或命中次数断点；源码变化后的旧断点必须先检查并重新设置。",
        input_model=BreakpointInput,
        action_name="add_breakpoint",
    ),
    "add_logpoint": _ToolRegistration(
        description="添加只记录日志而不暂停执行的 logpoint；适合观察值而不打断程序。",
        input_model=LogpointInput,
        action_name="add_logpoint",
    ),
    "remove_breakpoint": _ToolRegistration(
        description="移除指定路径和请求行上的断点，包括已失效的断点。",
        input_model=RemoveBreakpointInput,
        action_name="remove_breakpoint",
    ),
    "clear_all_breakpoints": _ToolRegistration(
        description="清除当前调试 session 的全部源码断点，包含失效断点。",
        input_model=_NoArgumentInput,
        action_name="clear_all_breakpoints",
    ),
    "list_breakpoints": _ToolRegistration(
        description=(
            "查看断点及运行状态，重点查看 relocation_status。"
            "已附加时只读取原选中运行（包括仍保留的终态），不切换目标。"
        ),
        input_model=_NoArgumentInput,
        action_name="list_breakpoints",
    ),
    "list_variable_names": _ToolRegistration(
        description="仅在 state.status=paused 时列出当前暂停位置可见的变量名和类型，不返回变量值。",
        input_model=VariableNamesInput,
        action_name="list_variable_names",
    ),
    "get_variables_values": _ToolRegistration(
        description="仅在 state.status=paused 时读取明确指定的变量值；不要绕过脱敏或读取全部变量。",
        input_model=VariableValuesInput,
        action_name="get_variables_values",
    ),
    "evaluate_expression": _ToolRegistration(
        description="仅在暂停帧求值；可能有副作用。表达式抛错返回 DEBUG_EVALUATION_FAILED，不要自动重试。",
        input_model=EvaluateExpressionInput,
        action_name="evaluate_expression",
    ),
}


def _build_tool(
    factory: DebuggingToolFactory,
    name: str,
    registration: _ToolRegistration,
) -> BaseTool:
    action = cast(
        Callable[..., Awaitable[str]], getattr(factory, registration.action_name)
    )
    return StructuredTool.from_function(
        coroutine=action,
        name=name,
        description=registration.description,
        args_schema=registration.input_model,
        metadata={"product_tool_contract": (name, 1)},
    )


def build_debugging_tools(factory: DebuggingToolFactory) -> list[BaseTool]:
    return [
        _build_tool(factory, name, registration)
        for name, registration in _TOOL_REGISTRATIONS.items()
    ]


def build_debugging_tool(
    factory: DebuggingToolFactory,
    tool_name: str,
) -> BaseTool:
    name = tool_name.strip()
    registration = _TOOL_REGISTRATIONS.get(name)
    if registration is None:
        raise ValueError(f"未知源码调试扩展工具: {tool_name}")
    return _build_tool(factory, name, registration)


def debugging_tool_input_json_schema(tool_name: str) -> dict[str, object]:
    """导出扩展目录与信封分发共同使用的调试目标参数 schema。"""
    registration = _TOOL_REGISTRATIONS.get(tool_name)
    if registration is None:
        raise ValueError(f"未知源码调试扩展工具: {tool_name}")
    return registration.input_model.model_json_schema()
