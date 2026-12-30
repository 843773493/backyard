from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import Field

from app.abstractions.session_subagent import (
    GENERAL_PURPOSE_SUBAGENT,
    DelegatedResultDeliveryMode,
    SessionSubagentProtocol,
)
from app.agents.tool_invocation_context import ToolInvocationContext
from app.core.execution_admission_context import require_current_execution_admission
from app.core.job_context import get_current_job_id
from app.schemas.internal_v2.session import SessionTaskContext


def create_session_subagent_tool(
    *,
    parent_session_id: str | None,
    parent_agent_id: str,
    session_subagent_service: SessionSubagentProtocol,
    invocation_context: ToolInvocationContext,
    agents: Mapping[str, Mapping[str, object]] | None = None,
) -> BaseTool:
    agent_choices = "；".join(
        f"{agent_id}: {agent['name']} {' '.join(str(agent.get('description') or '').split())[:120]}".strip()
        for agent_id, agent in sorted((agents or {}).items())
    )
    @tool(
        "task",
        description=(
            "为单项独立委派在当前会话内创建一个持久化 child thread。"
            "默认空历史；context.mode=last_completed_turn_fork 继承当前 Thread 最近完成的安全上下文。"
            "context.mode=view_prefix_fork 只需 item_id，可选 view_id 和 anchor_mode=inclusive|before，"
            "继承截至该 item 的有效上下文；来源始终为当前调用 Thread。"
            "本工具返回 child_thread_id、精确 child_thread_uri 与真实委派 admission 状态，"
            "结果稍后由后端自动回报父 Thread。当后端未装配真实 "
            "thread binder 时本工具直接报错（fail closed），不会创建无法执行 "
            "的 child thread；"
            "不要为寒暄、简单问题或单步操作创建 child thread。"
            "省略 agent_id 时继承当前执行的 Agent 与模型方案；显式切换 Agent 会同时切换其模型方案，"
            "派发前会本地校验该方案可用，不可用则拒绝派发并返回原因。"
            + (f"可选 Agent：{agent_choices}" if agent_choices else "")
        ),
    )
    async def task(
        description: Annotated[
            str,
            Field(description="完整、可独立执行的任务说明；必须包含必要背景、边界和预期产物"),
        ],
        subagent_type: Annotated[
            Literal["general-purpose"],
            Field(description=f"子 Agent 类型；当前仅支持 {GENERAL_PURPOSE_SUBAGENT}"),
        ] = GENERAL_PURPOSE_SUBAGENT,
        title: Annotated[
            str | None,
            Field(description="可选的简短 Thread 名称。请概括任务，不要粘贴任务说明；省略时按来源 Thread 的分支编号命名。", max_length=48),
        ] = None,
        context: Annotated[
            SessionTaskContext | None,
            Field(description="上下文初始化选择；省略或 empty 为空历史。仅继承当前调用 Thread，不复制活跃执行或 Goal。"),
        ] = None,
        agent_id: Annotated[
            str | None, Field(description="目标 Agent 的稳定 ID；省略时继承父执行的 Agent 和模型方案。", min_length=1),
        ] = None,
        result_delivery: Annotated[
            DelegatedResultDeliveryMode,
            Field(description="自动回报方式。start_or_steer_turn 优先在父轮安全边界交付，queue 固定排队开启新轮。"),
        ] = "start_or_steer_turn",
    ) -> dict[str, Any]:
        tool_call_id = invocation_context.require_tool_call_id()
        parent_job_id = get_current_job_id()
        if not parent_job_id:
            raise RuntimeError("task 工具调用缺少当前 job_id")

        binding = invocation_context.thread_binding
        if binding is None or binding.session_id != parent_session_id:
            raise RuntimeError("task 缺少精确 source thread binding")
        try:
            accepted = await session_subagent_service.delegate(
                parent_session_id=binding.session_id,
                parent_thread_id=require_current_execution_admission().thread_id,
                parent_agent_id=parent_agent_id,
                parent_job_id=parent_job_id,
                parent_tool_call_id=tool_call_id,
                description=description,
                title=title,
                subagent_type=subagent_type,
                context=context,
                agent_id=agent_id,
                result_delivery=result_delivery,
            )
        except ValueError as error:
            # 目标 Agent 方案不可用或参数非法属于可归因失败：交回模型换用可用 Agent
            # 或省略 agent_id 继承当前方案；不把整轮 Job 打死，也不静默回退到更贵的方案。
            raise ToolException(str(error)) from error
        return {
            "child_thread_id": accepted.child_thread_id,
            "child_thread_uri": accepted.child_thread_uri,
            "owner_session_id": accepted.owner_session_id,
            "delegation_id": accepted.delegation_id,
            "admission_state": accepted.admission_state,
            "status": "accepted",
            "message": (
                "child thread 已在当前会话内创建，初始执行由后端绑定运行。"
                "task 不等待最终文本；子 Agent 结果稍后自动回报创建它的父 Thread。"
            ),
        }

    # 原委派 owner 按调用身份串行创建。独立任务不能互相等待对方的结果。
    return task.model_copy(update={"metadata": {"backyard_independent_operation": True}})
