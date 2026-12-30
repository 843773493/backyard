from __future__ import annotations

from typing import Annotated

from langchain_core.tools import BaseTool, tool
from pydantic import Field

from app.agents.tool_invocation_context import ToolInvocationContext
from app.agents.tools.programmatic_runtime import ProgramError, execute_program
from app.core.phase_observer import observe_phase


def create_run_code_tool(*, invocation_context: ToolInvocationContext) -> BaseTool:
    """创建一次性程序编排入口；业务工具仍经当前执行的公共派发链路调用。"""

    @tool("run_code")
    async def run_code(
        code: Annotated[str, Field(min_length=1, max_length=32_000, description="一次性受限编排程序")],
    ) -> dict[str, object]:
        """用受限 Python 编排工具，支持 call(name, args)、parallel([(name, args), ...])。检查各项 status、result 后 return。扩展仍经 invoke_extension_tool。"""
        call_records: list[dict[str, object]] = []

        async def dispatch(calls: list[tuple[str, dict]]) -> list[dict]:
            results = await invocation_context.dispatch_programmatic_calls(calls)
            for result in results:
                record = {
                    key: result[key]
                    for key in ("operation_id", "sequence", "tool_name", "target", "status", "error", "result_ref", "receipt")
                    if key in result
                }
                call_records.append(record)
            return results

        try:
            return_value = await execute_program(code, dispatch=dispatch)
        except ProgramError as error:
            return {
                "status": "partial" if call_records else "failed",
                "calls": call_records,
                "error": str(error),
                "return_value": None,
            }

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
