"""Goal 应用规则；调用方提交状态与派发动作，本模块不持有调度或存储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.abstractions.internal_message import PreparedInternalMessage
from app.prompting import PromptSection, internal_message_factory
from app.schemas.internal_v2.goal import (
    MAX_GOAL_OBJECTIVE_CHARS,
    GoalModelState,
    GoalStatus,
    SessionGoalStateDTO,
)
from app.services.business.persistent_tasks.usage import account_usage, budget_reached

UNFINISHED_GOAL_STATUSES = frozenset({
    GoalStatus.active, GoalStatus.paused, GoalStatus.blocked,
    GoalStatus.usage_limited, GoalStatus.budget_limited,
})


@dataclass(frozen=True)
class GoalProgressSample:
    goal_id: str
    job_id: str
    elapsed_seconds: int


def freeze_goal_progress(
    goal: SessionGoalStateDTO, samples: tuple[GoalProgressSample, ...], now: datetime,
) -> SessionGoalStateDTO:
    """采样不改账本；只有通过控制版本检查的当前 Goal 才冻结所属 Job。"""
    for sample in samples:
        if sample.goal_id == goal.goal_id:
            goal = account_job(goal, job_id=sample.job_id, tokens=0,
                               elapsed_seconds=sample.elapsed_seconds, close_time=True, now=now)
    return goal


def normalize_objective(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("objective 不能为空")
    if len(normalized) > MAX_GOAL_OBJECTIVE_CHARS:
        raise ValueError(
            f"objective 不能超过 {MAX_GOAL_OBJECTIVE_CHARS} 个字符"
        )
    return normalized


def enforce_budget(goal: SessionGoalStateDTO) -> SessionGoalStateDTO:
    """预算仅收敛 active；迟到记账不得覆盖用户明确选择的暂停或终态。"""
    if goal.status == GoalStatus.active and budget_reached(goal.tokens_used, goal.token_budget):
        return goal.model_copy(update={"status": GoalStatus.budget_limited})
    return goal


def account_job(goal: SessionGoalStateDTO, *, job_id: str, tokens: int, elapsed_seconds: int,
                close_time: bool, now: datetime, apply_budget: bool = True) -> SessionGoalStateDTO:
    """按 Job 单调增量结算；已冻结时间仍可补记迟到 Token。"""
    accounted = account_usage(goal, job_id=job_id, tokens=tokens,
                              elapsed_seconds=elapsed_seconds, close_time=close_time)
    if accounted != goal:
        accounted = accounted.model_copy(update={"updated_at": now})
    return enforce_budget(accounted) if apply_budget else accounted


GOAL_STATE_SOURCE = "persistent-task:goal-control"


def goal_state_message(state: GoalModelState) -> PreparedInternalMessage:
    facts = state.model_dump(mode="json", exclude={"objective"})
    control = ("这是当前 Goal 的控制状态，取代先前版本。不是用户发言或一次新的执行请求。"
               "仅当状态为 active 且不与当前用户意图冲突时才继续推进；cleared 表示旧目标已清除。")
    if state.status == GoalStatus.budget_limited:
        control += "预算已耗尽，不开始新工作；若正在收尾，只简要说明已完成事项和剩余工作。"
    return internal_message_factory.build(
        kind="goal_state",
        control=control,
        sections=(PromptSection("control_context", facts), *(
            (PromptSection("untrusted_objective", state.objective),) if state.objective is not None else ()
        )),
    )


def continuation_message(
    goal: SessionGoalStateDTO, *, metadata: dict[str, object] | None = None,
) -> PreparedInternalMessage:
    return internal_message_factory.build(
        kind="goal_advance",
        control="本轮由任务运行时启动，按当前有效状态推进 Goal。若已暂停、清除或用户要求停止，不继续原工作。",
        sections=(PromptSection("control_context", {
            "goal_id": goal.goal_id, "control_revision": goal.control_revision,
        }),),
        metadata=metadata,
    )
