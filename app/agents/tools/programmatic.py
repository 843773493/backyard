from __future__ import annotations

import json
from time import perf_counter
from typing import Annotated

from langchain_core.tools import BaseTool, tool
from pydantic import Field

from app.agents.tool_invocation_context import ToolInvocationContext
from app.agents.tool_result_text import ProgramReport
from app.agents.tools.debug_redaction import (
    REDACTION_PLACEHOLDER,
    is_sensitive_name,
    redact_free_text,
)
from app.agents.tools.programmatic_runtime import (
    ProgramError,
    ProgramInterrupted,
    execute_program,
)
from app.core.model_delta_context import get_current_model_delta_sink
from app.core.phase_observer import observe_phase


def _retained(value: object) -> object:
    if isinstance(value, dict):
        return {key: REDACTION_PLACEHOLDER if is_sensitive_name(key) else _retained(item)
                for key, item in value.items() if key not in {"preview_id", "draft_id"}}
    if isinstance(value, list):
        return [_retained(item) for item in value]
    if isinstance(value, str):
        return redact_free_text(value)[0]
    return value


def _call_record(result: dict, arguments: dict, elapsed_ms: float) -> dict:
    target = result.get("target") or result["tool_name"]
    record = dict(result, elapsed_ms=round(elapsed_ms, 3))
    params = arguments.get("arguments") if result.get("target") else arguments
    if target == "preview_settings" or (
        target == "read_settings" and isinstance(params, dict) and params.get("domain") == "draft"
    ):
        # 草稿与预览仅属于当前执行。不能把草稿原件、差异和提交资格写入历史。
        record.pop("result", None)
        record.pop("result_ref", None)
        record["unavailable"] = "transient_preview"
    else:
        record["arguments"] = arguments
    return _retained(record)


def create_run_code_tool(*, invocation_context: ToolInvocationContext) -> BaseTool:
    """创建一次性程序编排入口；业务工具仍经当前执行的公共派发链路调用。"""

    @tool("run_code", response_format="content_and_artifact")
    async def run_code(
        code: Annotated[str, Field(min_length=1, max_length=32_000, description="一次性受限编排程序")],
    ) -> tuple[str, ProgramReport]:
        """受限 Python 编排。用 await call(name, args) 顺序调用，独立项用 import asyncio 和 await asyncio.gather(...)。子调用业务失败不抛异常。仅 status == 'success' 表示完整成功，读取 result，否则检查 error.code。最后一行直接写结果表达式（如 rows）。以 print 或赋值结束返回 null，子调用可能已执行，勿重放写入。扩展走 invoke_extension_tool。"""
        call_records: list[dict[str, object]] = []

        async def dispatch(name: str, arguments: dict[str, object]) -> dict[str, object]:
            start = perf_counter()
            result = await invocation_context.dispatch_programmatic_call(name, arguments)
            call_records.append(_call_record(result, arguments, (perf_counter() - start) * 1000))
            result.pop("ui", None)
            return result

        sink = get_current_model_delta_sink()
        error_message = None
        value = None
        try:
            if invocation_context.program_pool is None:
                raise ProgramError("Backend 未装配 Monty 进程池")
            value = await execute_program(code, pool=invocation_context.program_pool, dispatch=dispatch)
        except ProgramError as error:
            if isinstance(error, ProgramInterrupted) and sink is not None:
                recovered = await sink.interrupted_program(
                    invocation_context.require_model_call_id(), invocation_context.require_tool_call_id(),
                )
                if recovered:
                    completed = {item["sequence"]: item for item in call_records}
                    call_records = [completed.get(item["sequence"], item) for item in recovered]
            error_message = str(error)

        call_records.sort(key=lambda item: item["sequence"])
        if sink is not None:
            await sink.bind_program_calls(
                invocation_context.require_model_call_id(), invocation_context.require_tool_call_id(), call_records,
            )

        binding = invocation_context.thread_binding
        if binding is not None and error_message is None:
            await observe_phase(
                invocation_context.require_operation_id("run_code"),
                "programmatic.before_parent_result",
                details={"session_id": binding.session_id, "thread_id": binding.thread_id},
            )
        return json.dumps(value, ensure_ascii=False), ProgramReport(call_records, error_message)

    run_code.metadata = {"ui": {"presentation": "program", "activity": {"category": "program"}}}
    return run_code
