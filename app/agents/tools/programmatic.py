from __future__ import annotations

import json
from typing import Annotated

from langchain_core.tools import BaseTool, tool
from pydantic import Field

from app.agents.tool_invocation_context import ToolInvocationContext
from app.agents.tools.programmatic_runtime import (
    ProgramError,
    ProgramInterrupted,
    execute_program,
)
from app.core.model_delta_context import get_current_model_delta_sink
from app.core.phase_observer import observe_phase


def create_run_code_tool(*, invocation_context: ToolInvocationContext) -> BaseTool:
    """创建一次性程序编排入口；业务工具仍经当前执行的公共派发链路调用。"""

    @tool("run_code")
    async def run_code(
        code: Annotated[str, Field(min_length=1, max_length=32_000, description="一次性受限编排程序")],
    ) -> dict[str, object]:
        """受限 Python 编排。用 await call(name, args) 顺序调用，独立项用 import asyncio 和 await asyncio.gather(...)。检查 status、result，末尾表达式为返回值。扩展走 invoke_extension_tool。"""
        call_records: list[dict[str, object]] = []

        async def dispatch(name: str, arguments: dict[str, object]) -> dict[str, object]:
            result = await invocation_context.dispatch_programmatic_call(name, arguments)
            call_records.append({
                key: result[key]
                for key in ("operation_id", "sequence", "tool_name", "target", "status", "error", "result_ref", "receipt")
                if key in result
            })
            return result

        try:
            if invocation_context.program_pool is None:
                raise ProgramError("Backend 未装配 Monty 进程池")
            return_value = await execute_program(code, pool=invocation_context.program_pool, dispatch=dispatch)
        except ProgramError as error:
            if isinstance(error, ProgramInterrupted) and (sink := get_current_model_delta_sink()):
                recovered = await sink.interrupted_program(
                    invocation_context.require_model_call_id(), invocation_context.require_tool_call_id(),
                )
                if recovered:
                    return {**json.loads(recovered), "error": str(error), "return_value": None}
            return {
                "status": "partial" if call_records else "failed",
                "calls": call_records,
                "error": str(error),
                "return_value": None,
            }
        finally:
            call_records.sort(key=lambda item: item["sequence"])

        binding = invocation_context.thread_binding
        if binding is not None:
            await observe_phase(
                invocation_context.require_operation_id("run_code"),
                "programmatic.before_parent_result",
                details={"session_id": binding.session_id, "thread_id": binding.thread_id},
            )
        failed = any(record.get("status") != "succeeded" for record in call_records)
        return {
            "status": "partial" if failed else "completed",
            "calls": call_records,
            "return_value": return_value,
        }

    return run_code
