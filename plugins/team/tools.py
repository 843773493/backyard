from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field, StrictBool

from app.agents.policy.custom_tool_spec import TEAM_TOOL_IDS, ParsedCustomToolSpec
from app.agents.policy.tool_groups import ToolGroupDefinition
from app.core.execution_admission_context import require_current_execution_admission
from app.core.job_context import get_current_job_id
from app.schemas.internal_v2.team import (
    TeamCreateRequest,
    TeamTaskControlAction,
    TeamTaskPhase,
    TeamTaskStatus,
    TeamWorkMode,
)

if TYPE_CHECKING:
    from app.abstractions.team import TeamCoordinationProtocol
    from app.agents.custom_tools import CustomToolFactoryContext
    from app.agents.tool_invocation_context import ThreadRuntimeBinding


def _team_service(context: CustomToolFactoryContext) -> TeamCoordinationProtocol:
    if context.team_service is None:
        raise RuntimeError("团队工具需要 TeamCoordinationService")
    return context.team_service


def _team_requester(context: CustomToolFactoryContext) -> ThreadRuntimeBinding:
    _team_service(context).require_ready()
    binding = context.invocation_context.thread_binding
    admission = require_current_execution_admission()
    if binding is None or (binding.session_id, binding.thread_id) != (admission.session_id, admission.thread_id):
        raise RuntimeError("团队工具缺少与执行准入一致的 Thread 归属")
    return binding


TEAM_ID_PATTERN = r"^team_[0-9a-f]{32}$"


class TeamIdInput(BaseModel):
    team_id: str = Field(
        pattern=TEAM_ID_PATTERN,
        description="目标团队 ID，格式为 team_ 加 32 位小写十六进制字符",
    )


class AssignTeamTaskInput(TeamIdInput):
    assignee_thread_id: str = Field(description="当前 Session 内任务负责人 thread_id")
    title: str = Field(description="任务标题")
    description: str = Field(description="任务说明。提供计划引用时只写简短的分工说明，验收标准留在原文件。")
    plan_reference: str | None = Field(
        default=None,
        description="工作区相对文件路径，可附 #L42 或 #L42-L48 定位计划条目。",
    )
    phase: TeamTaskPhase
    cycle: int = Field(default=1, ge=1, description="开发—审查—测试循环编号")
    depends_on_task_ids: list[str] = Field(
        default_factory=list,
        description="必须已经 completed 的前置团队任务 ID",
    )
    start_assignee: StrictBool = Field(
        default=True,
        description=(
            "是否立即给负责人线程 启动 Job；主会话给自己登记开发任务时必须为 false"
        ),
    )


class TeamTaskIdInput(TeamIdInput):
    task_id: str = Field(description="团队任务 ID")


class ControlTeamTaskInput(TeamTaskIdInput):
    action: TeamTaskControlAction
    expected_execution_id: str | None = Field(description="团队面板返回的 execution_id；未派发的任务只能用 null 取消")


class UpdateTeamTaskInput(TeamTaskIdInput):
    status: TeamTaskStatus
    summary: str = Field(
        default="",
        description="当前结论；blocked/completed/failed 时必须提供",
    )


def create_team_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("create_team", args_schema=TeamCreateRequest)
    async def create_team(name: str) -> dict[str, object]:
        """创建团队，由当前 Session 的主 Thread 协调任务。"""
        requester = _team_requester(context)
        board = await team_service.create_team(
            requester_session_id=requester.session_id,
            requester_thread_id=requester.thread_id,
            name=name,
        )
        return board.model_dump(mode="json")
    return create_team


def create_list_my_teams_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("list_my_teams")
    async def list_my_teams() -> dict[str, object]:
        """列出当前 Thread 已加入的团队，包括协调和受委派的团队。"""
        requester = _team_requester(context)
        result = await team_service.list_teams(requester_session_id=requester.session_id, requester_thread_id=requester.thread_id)
        return result.model_dump(mode="json")
    return list_my_teams


def create_get_team_board_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("get_team_board", args_schema=TeamIdInput)
    async def get_team_board(team_id: str) -> dict[str, object]:
        """按 team_id 读取成员 thread_id、角色、任务状态和最近团队事件。"""
        requester = _team_requester(context)
        board = await team_service.get_board(
            requester_session_id=requester.session_id,
            requester_thread_id=requester.thread_id,
            team_id=team_id,
        )
        payload = board.model_dump(mode="json")
        summaries = await team_service.list_summaries(
            requester_session_id=board.session_id, requester_thread_id=requester.thread_id,
        )
        summary = next((item for item in summaries if item.team_id == team_id), None)
        if summary is not None:
            states = {task.task_id: task for task in summary.tasks}
            for task in payload["tasks"]:
                if (state := states.get(task["task_id"])) is not None:
                    task.update(execution_id=state.execution_id, execution_state=state.execution_state)
        return payload
    return get_team_board


def create_team_member_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("create_team_member")
    async def create_team_member(
        team_id: Annotated[
            str,
            Field(
                pattern=TEAM_ID_PATTERN,
                description="目标团队 ID，格式为 team_ 加 32 位小写十六进制字符",
            ),
        ],
        role: Annotated[str, Field(description="成员角色，例如 reviewer 或 tester")],
        startup_prompt: Annotated[
            str,
            Field(
                description=(
                    "新成员首次启动说明，只用于确认角色和团队协议；"
                    "实际工作必须再用 assign_team_task 登记和分派"
                )
            ),
        ],
        instructions: Annotated[
            str,
            Field(description="长期角色约束，例如审查重点、测试范围和禁止修改文件"),
        ] = "",
        work_mode: Annotated[
            TeamWorkMode,
            Field(description="团队职责模式；审查和测试通常用 read_only，但它不是文件沙箱"),
        ] = "read_only",
    ) -> dict[str, object]:
        """创建团队成员 Thread。首轮确认角色，实际工作通过 assign_team_task 分派。"""
        requester = _team_requester(context)
        parent_job_id = get_current_job_id()
        if not parent_job_id:
            raise RuntimeError("create_team_member 缺少当前 job_id")
        tool_call_id = context.invocation_context.require_tool_call_id()
        result = await team_service.create_member(
            requester_session_id=requester.session_id,
            requester_thread_id=requester.thread_id,
            requester_agent_id=context.agent_id,
            requester_job_id=parent_job_id,
            requester_tool_call_id=tool_call_id,
            team_id=team_id,
            role=role,
            startup_prompt=startup_prompt,
            instructions=instructions,
            work_mode=work_mode,
        )
        return result.model_dump(mode="json")
    return create_team_member


def create_assign_team_task_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("assign_team_task", args_schema=AssignTeamTaskInput)
    async def assign_team_task(
        team_id: str,
        assignee_thread_id: str,
        title: str,
        description: str,
        phase: TeamTaskPhase,
        cycle: int = 1,
        depends_on_task_ids: list[str] | None = None,
        start_assignee: bool = True,
        plan_reference: str | None = None,
    ) -> dict[str, object]:
        """登记并启动成员任务；完成状态会自动通知协调者，分派后不要阻塞轮询等待。"""
        requester = _team_requester(context)
        result = await team_service.assign_task(
            requester_session_id=requester.session_id,
            requester_thread_id=requester.thread_id,
            team_id=team_id,
            assignee_thread_id=assignee_thread_id,
            title=title,
            description=description,
            phase=phase,
            cycle=cycle,
            depends_on_task_ids=list(depends_on_task_ids or []),
            start_assignee=start_assignee,
            plan_reference=plan_reference,
        )
        return result.model_dump(mode="json")
    return assign_team_task


def create_control_team_task_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("control_team_task", args_schema=ControlTeamTaskInput)
    async def control_team_task(team_id: str, task_id: str, action: TeamTaskControlAction,
                                expected_execution_id: str | None) -> dict[str, object]:
        """以团队协调者身份精确暂停、继续、打断或取消已经登记的团队任务。"""
        requester = _team_requester(context)
        result = await team_service.control_task(
            session_id=requester.session_id, thread_id=requester.thread_id,
            team_id=team_id, task_id=task_id, action=action, expected_execution_id=expected_execution_id,
        )
        return result.model_dump(mode="json")
    return control_team_task


def create_update_team_task_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("update_team_task", args_schema=UpdateTeamTaskInput)
    async def update_team_task(
        team_id: str,
        task_id: str,
        status: TeamTaskStatus,
        summary: str = "",
    ) -> dict[str, object]:
        """更新当前线程负责的任务。完成、失败或阻塞会将任务结论交给团队协调者。"""
        requester = _team_requester(context)
        result = await team_service.update_task(
            requester_session_id=requester.session_id,
            requester_thread_id=requester.thread_id,
            team_id=team_id,
            task_id=task_id,
            status=status,
            summary=summary,
        )
        return result.model_dump(mode="json")
    return update_team_task


_TEAM_TOOL_GROUP = ToolGroupDefinition("team", "扩展工具 · 团队协作", "extension")
TEAM_TOOL_SPECS = tuple(
    ParsedCustomToolSpec(name, f"{__name__}:{factory.__name__}", {}, tool_id=name, group=_TEAM_TOOL_GROUP)
    for name, factory in zip(TEAM_TOOL_IDS, (
        create_team_tool,
        create_list_my_teams_tool,
        create_get_team_board_tool,
        create_team_member_tool,
        create_assign_team_task_tool,
        create_update_team_task_tool,
        create_control_team_task_tool,
    ), strict=True)
)
