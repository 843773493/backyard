from __future__ import annotations

import json
from collections.abc import Callable

from app.agents.tools.debug_redaction import (
    REDACTION_NOTICE,
    contains_redaction,
    redact_expression_value,
    redact_free_text,
)
from app.schemas.internal_v2.node_debug import (
    NodeDebugStackFrameDTO,
    NodeDebugStateDTO,
    NodeDebugWorkspaceStateDTO,
)

_ENDING_DEBUG_TOOLS = frozenset(
    {
        "stop_debugging",
        "continue_execution",
        "step_over",
        "step_into",
        "step_out",
        "restart_debugging",
    }
)
# 结束类调试工具在进程进入 exited/failed 终态时仍需附失效断点清单。
_FINAL_DEBUG_RUNTIME_STATUSES = frozenset({"exited", "failed"})
_RUN_STATE_TOOLS = _ENDING_DEBUG_TOOLS | {"start_debugging", "pause_execution", "list_breakpoints"}
_BREAKPOINT_STATE_TOOLS = {
    "start_debugging", "restart_debugging",
    "add_breakpoint", "add_logpoint", "remove_breakpoint", "clear_all_breakpoints", "list_breakpoints",
}
_MAX_TOOL_OUTPUT_LINES = 8
_MAX_TOOL_OUTPUT_LINE = 512


def _text_preview(text: str, limit: int = 1024) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _frame_payload(frame: NodeDebugStackFrameDTO) -> dict[str, object]:
    return frame.model_dump(mode="json", include={"function_name", "url", "path", "line", "column"})


def _is_program_output(line: str) -> bool:
    return not line.startswith("Debugger listening on ws://") and line not in {
        "Debugger attached.",
        "Waiting for the debugger to disconnect...",
        "For help, see: https://nodejs.org/en/docs/inspector",
    }


def _include_invalid_breakpoints(
    tool_name: str,
    state: NodeDebugStateDTO | NodeDebugWorkspaceStateDTO | None,
) -> bool:
    """start_debugging 始终附失效断点清单；其余结束类工具仅在进程已到 exited/failed 时附带。"""
    if tool_name == "start_debugging":
        return True
    return (
        tool_name in _ENDING_DEBUG_TOOLS
        and state is not None
        and state.status in _FINAL_DEBUG_RUNTIME_STATUSES
    )


def _json_result(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _state_payload(
    state: NodeDebugStateDTO | NodeDebugWorkspaceStateDTO | None, tool_name: str,
    *, include_evaluation: bool = False, file_uri: Callable[[str], str],
) -> dict[str, object] | None:
    if state is None:
        return None
    # 完整状态、动作审计和日志由调试 owner 保留；只投影当前动作需要的模型字段。
    payload = state.model_dump(mode="json", include={
        "status", "run_id", "active_configuration_id", "active_configuration_name",
        "script_path", "working_directory", "launch_profile_name", "paused_reason",
        "requires_restart", "source_changed_paths",
    })
    payload["scope"] = "thread" if isinstance(state, NodeDebugStateDTO) else "workspace"
    payload["error_message"] = _text_preview(redact_free_text(state.error_message)[0]) if state.error_message else None
    if tool_name in _BREAKPOINT_STATE_TOOLS:
        payload["breakpoints"] = [
            point.model_dump(mode="json", include={
                "path", "line", "column", "enabled", "condition", "hit_condition", "log_message",
                "verified", "actual_line", "original_line", "relocation_status", "relocation_message",
            })
            for point in state.breakpoints
        ]
    for field in ("script_path", "working_directory"):
        if isinstance(path := payload.get(field), str):
            payload[field] = file_uri(path)
    payload["source_changed_paths"] = [file_uri(path) for path in state.source_changed_paths]
    for point in payload.get("breakpoints", ()):
        point["path"] = file_uri(point["path"])
    if tool_name in _RUN_STATE_TOOLS:
        payload["call_stack"] = [_frame_payload(frame) for frame in state.call_stack[:8]]
        if len(state.call_stack) > 8:
            payload["call_stack_omitted"] = len(state.call_stack) - 8
        if state.status in _FINAL_DEBUG_RUNTIME_STATUSES and state.last_stopped_frame is not None:
            payload["last_stopped_frame"] = _frame_payload(state.last_stopped_frame)
        output = [line for line in state.output if _is_program_output(line)]
        if output:
            lines = [redact_free_text(line)[0] for line in output[-_MAX_TOOL_OUTPUT_LINES:]]
            payload["output"] = [_text_preview(line, _MAX_TOOL_OUTPUT_LINE) for line in lines]
        if len(output) > _MAX_TOOL_OUTPUT_LINES:
            payload["output_omitted"] = len(output) - _MAX_TOOL_OUTPUT_LINES
    if include_evaluation and state.last_evaluation is not None:
        evaluation = state.last_evaluation
        result = {"expression": _text_preview(redact_free_text(evaluation.expression)[0])}
        fields = {"error": evaluation.error} if evaluation.error is not None else {
            "value": evaluation.value, "type": evaluation.type, "description": evaluation.description,
        }
        for key, value in fields.items():
            if value is not None:
                result[key] = _text_preview(redact_expression_value(evaluation.expression, value)[0])
        payload["last_evaluation"] = result
    return payload


def _invalid_breakpoint_payload(
    state: NodeDebugStateDTO | NodeDebugWorkspaceStateDTO | None,
    file_uri: Callable[[str], str],
) -> list[dict[str, object]]:
    result = [
        point.model_dump(mode="json", include={
            "path", "line", "column", "original_line", "relocation_status", "relocation_message",
        })
        for point in (state.breakpoints if state is not None else [])
        if point.relocation_status != "current"
    ]
    for point in result:
        point["path"] = file_uri(point["path"])
    return result


def _success(
    message: str,
    state: NodeDebugStateDTO | NodeDebugWorkspaceStateDTO | None,
    *,
    tool_name: str,
    file_uri: Callable[[str], str],
) -> str:
    payload: dict[str, object] = {
        "ok": True,
        "message": message,
        "state": _state_payload(state, tool_name, include_evaluation=tool_name == "evaluate_expression", file_uri=file_uri),
    }
    if _include_invalid_breakpoints(tool_name, state):
        payload["invalid_breakpoints"] = _invalid_breakpoint_payload(state, file_uri)
    if contains_redaction(payload):
        payload["redaction_notice"] = REDACTION_NOTICE
    return _json_result(payload)


def _failure(
    code: str,
    message: str,
    state: NodeDebugStateDTO | NodeDebugWorkspaceStateDTO | None = None,
    *,
    tool_name: str = "",
    error_details: dict[str, object] | None = None,
    file_uri: Callable[[str], str],
) -> str:
    error_payload: dict[str, object] = {"code": code, "message": _text_preview(redact_free_text(message)[0])}
    if error_details:
        # 结构化失败必须携带定位字段（如冲突字段、期望值），模型才能自我修正。
        error_payload.update(error_details)
    payload: dict[str, object] = {
        "ok": False,
        "error": error_payload,
        "state": _state_payload(state, tool_name, include_evaluation=code == "DEBUG_EVALUATION_FAILED", file_uri=file_uri),
    }
    if _include_invalid_breakpoints(tool_name, state):
        payload["invalid_breakpoints"] = _invalid_breakpoint_payload(state, file_uri)
    if contains_redaction(payload):
        payload["redaction_notice"] = REDACTION_NOTICE
    return _json_result(payload)
