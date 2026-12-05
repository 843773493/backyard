from __future__ import annotations

from typing import Annotated, Literal

from langchain_core.tools import BaseTool, ToolException, tool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.abstractions.state_conflict import ClientStateConflictError
from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.core.exceptions import NotFoundError
from app.core.resource_uri import thread_resource_uri
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.goal import (
    MAX_GOAL_OBJECTIVE_CHARS,
    GoalStatus,
    SessionGoalClearRequest,
    SessionGoalSetRequest,
    goal_public_view,
)
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskConfigurationDTO,
    PersistentTaskControlRequest,
    PersistentTaskCreateRequest,
    PersistentTaskUpdateRequest,
)
from app.services.business.persistent_task_service import PersistentTaskService
from app.services.business.session_goal_service import GoalRequestRejected
from app.services.orchestration.persistent_tasks.goal_control import (
    clear_goal,
    set_goal,
)

_TaskAction = Literal["list", "get", "create", "edit", "pause", "resume", "complete", "block", "delete"]
_GoalStatusActions = {"pause": GoalStatus.paused, "complete": GoalStatus.complete, "block": GoalStatus.blocked}


class GoalFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_GOAL_OBJECTIVE_CHARS)
    ] | None = None
    token_budget: int | None = Field(
        default=None, gt=0,
        description="仅在用户明确指定预算时填写。创建时省略表示无上限，编辑时省略保留原预算。编辑时用 null 取消上限。",
    )


async def _manage_goal(
    service: PersistentTaskService, context: ToolInvocationContext, session_id: str,
    action: _TaskAction, expected_revision: int | None, fields: GoalFields | None,
) -> object:
    runtime = service.runtime
    goals = runtime.goals
    if action in ("get", "list"):
        goal = await goals.get(session_id)
        return None if goal is None else goal_public_view(goal).model_dump(mode="json")

    if action == "create":
        if fields is None or fields.objective is None:
            raise ToolException("创建 Goal 时需要填写 goal.objective")
        goal = await goals.create_for_agent(session_id, fields.objective, fields.token_budget)
        return goal_public_view(goal).model_dump(mode="json")

    # 模型可在续跑中报告终态，保留现有 Goal 的执行结算规则。
    if action in _GoalStatusActions:
        goal = await goals.update_for_agent(session_id, _GoalStatusActions[action])
        return goal_public_view(goal).model_dump(mode="json")

    if expected_revision is None:
        raise ToolException("请先读取 Goal，并传入 control_revision 作为 expected_revision")
    operation_id = context.require_operation_id("manage_task")
    if action == "delete":
        result = await clear_goal(runtime, session_id, SessionGoalClearRequest(
            operation_id=operation_id, expected_control_revision=expected_revision,
        ))
    else:
        changes = fields.model_dump(exclude_unset=True) if fields is not None else {}
        if action == "edit" and changes.get("objective") is None and "token_budget" not in changes:
            raise ToolException("请在 goal 中提供目标内容或 token 预算")
        result = await set_goal(runtime, session_id, SessionGoalSetRequest(
            operation_id=operation_id, expected_control_revision=expected_revision,
            status=GoalStatus.active if action == "resume" else None, **changes,
        ), existing_only=True)
    return result.model_dump(mode="json")


async def _manage_automation(
    service: PersistentTaskService, context: ToolInvocationContext, binding: ThreadRuntimeBinding,
    action: _TaskAction, task_id: str | None, expected_revision: int | None,
    configuration: PersistentTaskConfigurationDTO | None,
) -> object:
    session_id, thread_id = binding.session_id, binding.thread_id
    if action in ("complete", "block"):
        raise ToolException("自动化的状态由调度结果决定，可用 delete 终止")
    if action in ("create", "edit"):
        if configuration is None or not service.targets_thread(configuration, session_id, thread_id):
            raise ToolException("configuration 的动作目标必须是当前 Thread")
    elif configuration is not None:
        raise ToolException("只有 create 和 edit 接受 configuration")
    if action == "list":
        tasks = await run_sync_shielded(service.list, session_id)
        return {
            "thread_uri": thread_resource_uri(service.runtime.store.workspace_id, session_id, thread_id),
            "tasks": [
                {
                    "task_id": task.task_id, "name": task.configuration.name,
                    "revision": task.revision, "lifecycle": task.lifecycle,
                }
                for task in tasks
                if task.configuration is not None and service.targets_thread(task.configuration, session_id, thread_id)
            ],
        }
    if action == "create":
        try:
            task = await service.create(PersistentTaskCreateRequest(
                idempotency_key=context.require_operation_id("manage_task"), configuration=configuration,
            ))
        except ValueError as error:
            raise ToolException(str(error)) from error
        return task.model_dump(mode="json")

    if task_id is None:
        raise ToolException("请先查询自动化任务，使用返回的 task_id")
    try:
        task = await run_sync_shielded(service.get, task_id)
    except KeyError as error:
        raise ToolException("自动化任务不存在或动作目标不属于当前 Thread") from error
    if task.configuration is None or not service.targets_thread(task.configuration, session_id, thread_id):
        raise ToolException("自动化任务不存在或动作目标不属于当前 Thread")
    if action == "get":
        return task.model_dump(mode="json")
    if expected_revision is None:
        raise ToolException("请先读取任务，并传入 revision 作为 expected_revision")
    if action == "edit":
        try:
            task = await service.update(task_id, PersistentTaskUpdateRequest(
                expected_revision=expected_revision, configuration=configuration,
            ))
        except ValueError as error:
            raise ToolException(str(error)) from error
    else:
        task = await service.control(task_id, PersistentTaskControlRequest(
            expected_revision=expected_revision, action="terminate" if action == "delete" else action,
        ))
    return task.model_dump(mode="json")


def create_manage_task_tool(*, service: PersistentTaskService, invocation_context: ToolInvocationContext) -> BaseTool:
    @tool
    async def manage_task(
        kind: Literal["goal", "automation"],
        action: _TaskAction,
        task_id: Annotated[str, Field(min_length=1)] | None = None,
        expected_revision: Annotated[int, Field(ge=1)] | None = None,
        goal: GoalFields | None = None,
        configuration: Annotated[
            PersistentTaskConfigurationDTO | None,
            Field(description=(
                "自动化的完整配置，仅用于 create 和 edit。trigger 决定何时触发。"
                "固定间隔用 builtin.interval 和 interval_seconds，定时用 builtin.cron 和 expression，"
                "按用户要求填写 timezone。condition 决定触发后是否投递。"
                "无需判断时用 builtin.always，有条件时用对应的 rule、script 或 model 参数。"
                "模型判断使用独立于动作目标和执行结束来源的 Thread。"
                "context.content 填要送给目标 Thread 的正文。"
                "向当前 Thread 投递时，用 builtin.runtime_source 并把 list 返回的 thread_uri 填入 target_uri。"
                "只发布上下文用 context_only，发布后还要执行一轮用 context_and_run。"
            )),
        ] = None,
    ) -> object:
        """查看或管理当前 Thread 的持久任务。

        kind=goal 管理主 Thread 的长期目标。用 get 查询状态、预算和用量。只有用户明确要求时，才可 create、edit、pause、resume 或 delete。
        create 用 goal.objective 填写目标。已有未完成 Goal 时，创建会被拒绝；用户要修改原目标时用 edit。
        edit、resume、delete 用 get 返回的 control_revision 作为 expected_revision。resume 前先处理已耗尽的预算。delete 清除当前目标并保留历史。
        pause 只适用于进行中的 Goal。根据工具回执报告状态；确认暂停后结束本轮 Goal 工作。
        目标实际完成且无遗留工作才可 complete。有预算的 Goal 完成后，报告工具返回的最终 token 用量。
        同一阻塞连续出现至少三轮，且需要用户输入或外部状态变化才能推进时，才可 block。恢复后重新计数。
        困难、缓慢、需要澄清和预算即将耗尽均不构成完成或阻塞。

        kind=automation 管理以当前 Thread 为动作目标的任务。list 返回目标 thread_uri 和已有任务；用 task_id 调用 get 查看完整配置和状态。
        只有用户明确要求时，才可 create、edit、pause、resume 或 delete。create 和 edit 提供完整 configuration，动作目标须为当前 Thread。
        edit、pause、resume、delete 用 get 返回的 revision 作为 expected_revision。delete 终止任务并保留历史。
        以工具返回的 lifecycle 确认变更。自动化的完成和阻塞由调度结果决定。
        """
        binding = invocation_context.thread_binding
        if binding is None:
            raise RuntimeError("任务工具缺少精确 ThreadRuntimeBinding")
        session_id, thread_id = binding.session_id, binding.thread_id
        try:
            if kind == "goal":
                if task_id is not None or configuration is not None or (goal is not None and action not in ("create", "edit")):
                    raise ToolException("Goal 由当前 Thread 定位，只有 create 和 edit 接受 goal 参数")
                await service.runtime.goals.assert_agent_thread(session_id, thread_id)
                return await _manage_goal(service, invocation_context, session_id, action, expected_revision, goal)

            if goal is not None:
                raise ToolException("自动化使用 configuration 参数")
            return await _manage_automation(
                service, invocation_context, binding, action, task_id, expected_revision, configuration,
            )
        except (GoalRequestRejected, ClientStateConflictError, SessionDeletionPendingError, NotFoundError) as error:
            raise ToolException(str(error)) from error

    manage_task.handle_tool_error = True
    return manage_task
