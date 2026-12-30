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
from app.services.infrastructure.client_actions import existing_window_request
from app.services.orchestration.persistent_tasks.goal import (
    require_goal_revision_for_model_call,
)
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
    ] | None = Field(default=None, description="应保留用户要求的完整目标，不要缩写成标题。")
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
        binding = context.thread_binding
        assert binding is not None
        goal_id, control_revision = await run_sync_shielded(
            require_goal_revision_for_model_call, runtime, session_id, binding.thread_id,
            model_call_id=context.require_model_call_id(),
        )
        goal = await goals.update_for_agent(session_id, _GoalStatusActions[action],
                                           goal_id=goal_id, control_revision=control_revision)
        return goal_public_view(goal).model_dump(mode="json")

    if expected_revision is None:
        raise ToolException("请先读取 Goal，并传入 control_revision 作为 expected_revision")
    operation_id = context.require_operation_id("manage_task")
    if action == "delete":
        result = await clear_goal(runtime, session_id, SessionGoalClearRequest(
            operation_id=operation_id, expected_control_revision=expected_revision,
        ), origin="model")
    else:
        changes = fields.model_dump(exclude_unset=True) if fields is not None else {}
        if action == "edit" and changes.get("objective") is None and "token_budget" not in changes:
            raise ToolException("请在 goal 中提供目标内容或 token 预算")
        result = await set_goal(runtime, session_id, SessionGoalSetRequest(
            operation_id=operation_id, expected_control_revision=expected_revision,
            status=GoalStatus.active if action == "resume" else None, **changes,
        ), existing_only=True, origin="model")
    return result.model_dump(mode="json")


async def _manage_persistent_task(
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
        if existing_window_request(configuration.context.content):
            raise ToolException("只有用户可在任务编辑器中指定附着现有窗口，请使用独立页面")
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
        kind: Annotated[
            Literal["goal", "persistent_task"],
            Field(description="goal 是当前会话主 Thread 的单个持续目标；持久任务 是当前 Thread 的定时或条件任务。"),
        ],
        action: _TaskAction,
        task_id: Annotated[
            str, Field(min_length=1, description="只用于定位已有持久任务，使用 list 返回的 task_id。Goal 不传此字段。"),
        ] | None = None,
        expected_revision: Annotated[
            int, Field(ge=1, description=(
                "Goal 的 edit/resume/delete 使用当前 Goal 状态中的 control_revision；不可见时才先 get。"
                "pause/complete/block 不需要传版本。"
                "已有 持久任务的变更用 get 返回的 revision。"
            )),
        ] | None = None,
        goal: Annotated[
            GoalFields | None,
            Field(description="只用于 Goal 的 create/edit。传 JSON 对象，不是字符串、目标 ID 或查询条件。"),
        ] = None,
        configuration: Annotated[
            PersistentTaskConfigurationDTO | None,
            Field(description=(
                "只用于 持久任务的 create/edit。传完整 JSON 对象，不要把对象编码成字符串。"
                "trigger、condition、context、action 是内层对象；各自填写 type_id 和字符串 version=\"1\"，不要把内层字段写在 configuration 顶层。"
                "间隔用 builtin.interval 和 interval_seconds；定时用 builtin.cron、expression 和 timezone。"
                "由外部事件触发用 builtin.external。"
                "无条件用 builtin.always；JSON 字段比较用 builtin.rule，rule 内用 pointer（JSON Pointer）和 expected。"
                "需要检查当前工作区状态时可用 builtin.script，配置 script.command（程序和参数数组）、"
                "timeout_seconds、output_limit_bytes、memory_limit_mb。命令在工作区根执行，"
                "可从 stdin 的 JSON 读取 trigger.scheduled_for（计划时刻，ISO 8601）；时间限制和外部状态须同时满足。"
                "脚本正常完成时退出码为 0，stdout 只输出一个 JSON 对象，含 decision（wait 或 proceed）和 reason；"
                "条件不满足应返回 wait，不是以非零退出码报错。"
                "模型判断使用独立于动作目标和执行结束来源的 Thread。"
                "完整处理历史时用 condition.type_id=builtin.model 和 condition.model.history。"
                "targets 列出选定的 gateway_id、workspace_id 和适用的 connection_id。"
                "range 用 absolute、current_week 或 previous_week；绝对范围传带时区的 start、end（半开区间），"
                "相对周传用户的 IANA timezone。按用户要求用 include_tool_results 纳入工具结果。"
                "正文用 context.type_id=builtin.literal 和 content。"
                "向当前 Thread 投递用 action.type_id=builtin.runtime_source；先用 kind=persistent_task、action=list，"
                "将返回的 thread_uri 原样用作 action.target_uri，不要写 current 或自行拼接。"
                "delivery_mode 默认 queue，进入目标 Thread 的普通待发队列。"
                "start_or_steer_turn 由目标 Thread 在安全边界采用或独立开轮。"
                "context_only 只发布上下文；mailbox 只将事件内容持久收件，持续状态不能使用邮箱。"
                "用户明确选择长期记忆作为完整历史任务的输出时，用 action.type_id=builtin.history_memory，"
                "以当前 Thread 为 target_uri，memory_audience 用用户选定的 workspace 或 home；"
                "确认前列明取材范围、受众、目标库和连接。省略 action.memory_target 时，workspace 写当前项目，"
                "home 绑定确认时选定的个人来源。改选或停用后须重新确认，编辑时保留返回的 memory_default。"
                "用户明确指定目标时，memory_target 填 gateway_id 和适用的 connection_id，项目库另填 workspace_id，"
                "个人库必须省略 workspace_id。显式指定的目标不随默认来源切换。"
                "只需要首次成功投递时用 policies.completion=after_delivery。"
            )),
        ] = None,
    ) -> object:
        """查看或管理当前 Thread 的持久任务。

        kind=goal 已由当前会话定位，不传任何 ID。查询只需 kind 和 action=get。
        只有用户明确要求时，才可 create、edit、pause、resume 或 delete。
        用户要求新建时直接用 create 和 goal.objective 写完整目标，无需先 get；若已有未完成 Goal，工具会明确拒绝，不覆盖。
        用户要求修改现有 Goal 时用 edit，不要重新创建。
        pause 只需 kind=goal、action=pause，可直接暂停进行中的目标，返回提交后的状态。
        edit、resume、delete 需要当前控制版本；resume 前先处理已耗尽的预算。delete 清除当前目标并保留历史。
        验证完整目标确已完成且无遗留工作才可 complete。有预算的 Goal 完成后，报告工具返回的最终 token 用量。
        仅当同一阻塞连续至少三轮且必须依赖用户输入或外部变化才能推进时，才可 block；恢复后重新计数。
        困难、缓慢或预算即将耗尽不是完成或阻塞；等待外部操作时确认确有未结束的操作，不空转。

        kind=persistent_task 管理以当前 Thread 为动作目标的任务。list 返回目标 thread_uri 和已有任务；用 task_id 调用 get 查看完整配置和状态。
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
                if task_id is not None:
                    raise ToolException("Goal 由当前会话定位；删除 task_id 后重试")
                if configuration is not None:
                    raise ToolException("configuration 仅用于持久任务；Goal 的目标与预算使用 goal 对象")
                if goal is not None and action not in ("create", "edit"):
                    raise ToolException(f"Goal 的 {action} 不接受 goal 参数；只有 create 和 edit 需要目标字段")
                await service.runtime.goals.assert_agent_thread(session_id, thread_id)
                return await _manage_goal(service, invocation_context, session_id, action, expected_revision, goal)

            if goal is not None:
                raise ToolException("自动化使用 configuration 参数")
            return await _manage_persistent_task(
                service, invocation_context, binding, action, task_id, expected_revision, configuration,
            )
        except (GoalRequestRejected, ClientStateConflictError, SessionDeletionPendingError, NotFoundError) as error:
            raise ToolException(str(error)) from error

    manage_task.handle_tool_error = True
    return manage_task
