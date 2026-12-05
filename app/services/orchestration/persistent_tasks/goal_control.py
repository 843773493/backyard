"""HTTP 与模型工具共用的 Goal 控制请求编排。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.schemas.internal_v2.goal import (
    GoalStatus,
    SessionGoalClearRequest,
    SessionGoalOperationResultDTO,
    SessionGoalSetRequest,
    goal_public_view,
)
from app.services.business.session_goal_service import (
    TOKEN_BUDGET_UNSET,
)
from app.services.infrastructure.persistent_tasks.goals import GoalOperationReplayError
from app.services.orchestration.persistent_tasks.goal import sample_goal_progress

if TYPE_CHECKING:
    from app.services.orchestration.persistent_tasks.runtime import (
        PersistentTaskRuntime,
    )


async def set_goal(
    runtime: PersistentTaskRuntime, session_id: str, payload: SessionGoalSetRequest,
    *, existing_only: bool = False,
) -> SessionGoalOperationResultDTO:
    goals, sessions = runtime.goals, runtime._sessions
    token_budget = payload.token_budget if "token_budget" in payload.model_fields_set else TOKEN_BUDGET_UNSET
    replay = await goals.replay_set(
        session_id, objective=payload.objective, status=payload.status,
        token_budget=token_budget, replace=payload.replace,
        expected_control_revision=payload.expected_control_revision, operation_id=payload.operation_id,
    )
    if replay is not None:
        return replay
    previous_goal = await goals.get(session_id)
    progress = ()
    if payload.replace or (payload.status is not None and payload.status != GoalStatus.active):
        progress = await sample_goal_progress(runtime, session_id)
    try:
        async with sessions.session_write_admission(session_id):
            if payload.status in (None, GoalStatus.active):
                sessions.assert_new_work(session_id)
            goal = await goals.set(
                session_id, objective=payload.objective, status=payload.status,
                token_budget=token_budget, replace=payload.replace,
                expected_control_revision=payload.expected_control_revision,
                operation_id=payload.operation_id, progress=progress, existing_only=existing_only,
            )
    except GoalOperationReplayError as replay:
        return SessionGoalOperationResultDTO.model_validate(replay.result)

    if goal.status == GoalStatus.active and goal.control_revision == payload.expected_control_revision + 1:
        if (
            not payload.replace
            and payload.objective is not None
            and previous_goal is not None
            and previous_goal.objective != goal.objective
        ):
            await runtime.request_goal(session_id, objective=goal)
        await runtime.request_goal(session_id)
    return SessionGoalOperationResultDTO(
        session_id=session_id, thread_id=goal.thread_id, operation_id=payload.operation_id,
        status="applied", control_revision=goal.control_revision, sync_version=goal.sync_version,
        goal=goal_public_view(goal),
    )


async def clear_goal(
    runtime: PersistentTaskRuntime, session_id: str, payload: SessionGoalClearRequest,
) -> SessionGoalOperationResultDTO:
    goals = runtime.goals
    replay = await goals.replay_clear(
        session_id, operation_id=payload.operation_id,
        expected_control_revision=payload.expected_control_revision,
    )
    if replay is not None:
        return replay
    progress = await sample_goal_progress(runtime, session_id)
    async with runtime._sessions.session_write_admission(session_id):
        return await goals.clear(
            session_id, operation_id=payload.operation_id,
            expected_control_revision=payload.expected_control_revision, progress=progress,
        )
