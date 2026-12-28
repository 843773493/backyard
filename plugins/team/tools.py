from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, TypeVar

from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field, StrictBool

from app.agents.policy.custom_tool_spec import TEAM_TOOL_IDS, ParsedCustomToolSpec
from app.agents.policy.tool_groups import ToolGroupDefinition
from app.core.execution_admission_context import require_current_execution_admission
from app.core.failures import failure_detail
from app.core.job_context import get_current_job_id
from app.schemas.internal_v2.team import (
    TeamCreateRequest,
    TeamTaskControlAction,
    TeamTaskOperationDTO,
    TeamTaskPhase,
    TeamTaskStatus,
    TeamWorkMode,
)

from .rules import TeamAssignmentConflict, TeamInputRejected, TeamPermissionDenied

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


class MemberSpec(BaseModel, extra="forbid"):
    role: str = Field(description="成员角色，例如 reviewer 或 tester")
    startup_prompt: str = Field(description="首次只确认角色和协议，实际工作另用 assign_team_task 分派")
    instructions: str = Field(default="", description="长期角色约束")
    work_mode: TeamWorkMode = Field(default="read_only", description="职责模式，不是文件沙箱")


class CreateMemberInput(TeamIdInput, MemberSpec):
    additional_members: list[MemberSpec] = Field(default_factory=list, max_length=31, description="同批其余成员，按输入顺序逐项返回")


class TaskSpec(BaseModel, extra="forbid"):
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


class AssignTeamTaskInput(TeamIdInput, TaskSpec):
    additional_tasks: list[TaskSpec] = Field(default_factory=list, max_length=31, description="同批其余分派，前置任务必须已完成")


class TeamTaskIdInput(TeamIdInput):
    task_id: str = Field(description="团队任务 ID")


class ControlTeamTaskInput(TeamTaskIdInput):
    action: TeamTaskControlAction
    expected_pause_id: str | None = Field(default=None, min_length=1, description="继续时必填，使用当前团队看板的 pause_id")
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
        """读取看板及成员的委派树。bound 只表示受理，执行看 execution_outcome，回报看 delivery_state。"""
        requester = _team_requester(context)
        return await team_service.board_activity(
            requester_session_id=requester.session_id, requester_thread_id=requester.thread_id, team_id=team_id,
        )
    return get_team_board


_Item = TypeVar("_Item", MemberSpec, TaskSpec)


async def _run_items(
    first: _Item, additional: list[_Item] | None, call_id: str,
    execute: Callable[[_Item, str], Awaitable[dict[str, object]]],
) -> dict[str, object]:
    if not additional:
        return await execute(first, call_id)
    results = []
    for index, item in enumerate([first, *additional]):
        try:
            receipt = await execute(item, call_id if index == 0 else f"{call_id}:{index}")
        except (TeamInputRejected, TeamPermissionDenied, TeamAssignmentConflict) as error:
            results.append({"index": index, "status": "rejected", "error": str(error)})
        except Exception as error:  # noqa: BLE001 — 已提交项必须返回，未知异常停止余项并暴露诊断。
            detail = failure_detail(error, stage="batch", label=f"团队批量操作第 {index + 1} 项未确认")
            results.append({"index": index, "status": "unconfirmed", "error": detail})
            results.extend({"index": i, "status": "not_attempted"} for i in range(index + 1, len(additional) + 1))
            break
        else:
            results.append({**receipt, "index": index, "status": "accepted"})
    return {"results": results}


def _task_receipt(result: TeamTaskOperationDTO) -> dict[str, object]:
    return {
        "team_id": result.board.team_id, "version": result.board.version,
        "task": result.task.model_dump(mode="json", include={
            "task_id", "assignee_thread_id", "status", "assigned_job_id", "assigned_turn_id", "error",
        }, exclude_none=True),
        "dispatched_job_id": result.dispatched_job_id,
    }


def create_team_member_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("create_team_member", args_schema=CreateMemberInput)
    async def create_team_member(
        team_id: str, role: str, startup_prompt: str, instructions: str = "", work_mode: TeamWorkMode = "read_only",
        additional_members: list[MemberSpec] | None = None,
    ) -> dict[str, object]:
        """创建成员，可用 additional_members 一次追加多名。只回报准入，实际工作用 assign_team_task。"""
        requester = _team_requester(context)
        parent_job_id = get_current_job_id()
        if not parent_job_id:
            raise RuntimeError("create_team_member 缺少当前 job_id")

        async def create(item: MemberSpec, identity: str) -> dict[str, object]:
            result = await team_service.create_member(
                requester_session_id=requester.session_id, requester_thread_id=requester.thread_id,
                requester_agent_id=context.agent_id, requester_job_id=parent_job_id,
                requester_tool_call_id=identity, team_id=team_id, **item.model_dump(),
            )
            return {
                "team_id": team_id, "version": result.board.version, "child_thread_id": result.child_thread_id,
                "child_admission_state": result.child_admission_state,
                "member": result.member.model_dump(mode="json", include={"thread_id", "role", "work_mode", "source"}),
            }

        first = MemberSpec(role=role, startup_prompt=startup_prompt, instructions=instructions, work_mode=work_mode)
        return await _run_items(first, additional_members, context.invocation_context.require_operation_id("create_team_member"), create)
    return create_team_member


def create_assign_team_task_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("assign_team_task", args_schema=AssignTeamTaskInput)
    async def assign_team_task(
        team_id: str, assignee_thread_id: str, title: str, description: str, phase: TeamTaskPhase,
        cycle: int = 1, depends_on_task_ids: list[str] | None = None, start_assignee: bool = True,
        plan_reference: str | None = None, additional_tasks: list[TaskSpec] | None = None,
    ) -> dict[str, object]:
        """登记成员任务，可用 additional_tasks 批量分派。完成后通知协调者，不要阻塞轮询等待。"""
        requester = _team_requester(context)

        async def assign(item: TaskSpec, identity: str) -> dict[str, object]:
            result = await team_service.assign_task(
                requester_session_id=requester.session_id, requester_thread_id=requester.thread_id,
                team_id=team_id, requester_tool_call_id=identity, **item.model_dump(),
            )
            return _task_receipt(result)

        first = TaskSpec(assignee_thread_id=assignee_thread_id, title=title, description=description,
                         phase=phase, cycle=cycle, depends_on_task_ids=depends_on_task_ids or [],
                         start_assignee=start_assignee, plan_reference=plan_reference)
        return await _run_items(first, additional_tasks, context.invocation_context.require_operation_id("assign_team_task"), assign)
    return assign_team_task


def create_control_team_task_tool(context: CustomToolFactoryContext) -> BaseTool:
    team_service = _team_service(context)

    @tool("control_team_task", args_schema=ControlTeamTaskInput)
    async def control_team_task(team_id: str, task_id: str, action: TeamTaskControlAction,
                                expected_execution_id: str | None, expected_pause_id: str | None = None) -> dict[str, object]:
        """以团队协调者身份精确暂停、继续、打断或取消已经登记的团队任务。"""
        requester = _team_requester(context)
        result = await team_service.control_task(
            session_id=requester.session_id, thread_id=requester.thread_id,
            team_id=team_id, task_id=task_id, action=action, expected_execution_id=expected_execution_id,
            expected_pause_id=expected_pause_id,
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
        return _task_receipt(result)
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
