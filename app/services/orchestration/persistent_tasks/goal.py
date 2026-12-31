"""Goal 应用的一次工作；排队、并发、恢复及关闭由通用 worker 持有。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from app.abstractions.internal_message import PreparedInternalMessage
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.schemas.internal_v2.goal import GoalModelState, GoalStatus, SessionGoalStateDTO
from app.schemas.internal_v2.job import JobDTO
from app.schemas.internal_v2.task_usage import TaskDispatchDTO
from app.services.business.persistent_tasks.goal import (
    GOAL_STATE_SOURCE,
    GoalProgressSample,
    continuation_message,
    goal_state_message,
)
from app.services.business.session_goal_service import GoalRequestRejected
from app.services.orchestration.persistent_tasks.usage import (
    bind_execution,
    execution_sample,
)

if TYPE_CHECKING:
    from app.services.orchestration.persistent_tasks.runtime import (
        PersistentTaskRuntime,
    )


GoalWorkKind = Literal["idle", "agent_end", "failed", "cancelled", "recover_retired_usage"]


@dataclass(frozen=True)
class GoalWork:
    session_id: str
    kind: GoalWorkKind = "idle"
    job: JobDTO | None = None
    goal: SessionGoalStateDTO | None = None
    request_id: str | None = None
    gateway_id: str | None = None
    recovering: bool = False
    owner_id: str | None = None
    idle_thread_id: str | None = None
    idle_trigger_id: str | None = None

    def continuation_thread(self, goal: SessionGoalStateDTO | None) -> tuple[str, str] | None:
        if (self.kind != "idle" or goal is None or goal.status != GoalStatus.active
                or (self.job is not None and self.job.thread_id != goal.thread_id)
                or (self.idle_thread_id is not None and self.idle_thread_id != goal.thread_id)):
            return None
        return self.session_id, goal.thread_id


async def _settle_budget(runtime: PersistentTaskRuntime, admission: ExecutionAdmission, state: GoalModelState) -> bool:
    """只给已绑定的原执行记账，返回本次执行是否属于该目标。"""
    entry = await run_sync_shielded(runtime.store.goal_job_accounting, state.goal_id, admission.job_id)
    if entry is None or entry.execution is None or entry.execution.execution_id != admission.execution_id:
        return False
    if state.status == GoalStatus.active:
        progress, elapsed = await execution_sample(runtime, admission.job_id, entry.execution)
        if progress.total_tokens > entry.tokens:
            await runtime.goals.account_job(
                admission.session_id, job_id=admission.job_id, tokens=progress.total_tokens, elapsed_seconds=elapsed,
                goal_id=state.goal_id, expected_control_revision=state.control_revision,
            )
    return True


async def prepare_goal_context(runtime: PersistentTaskRuntime, admission: ExecutionAdmission) -> bool:
    """批次闭合之后结算已提交调用；返回本次是否只允许无工具收尾。"""
    session_id, thread_id, job_id = admission.session_id, admission.thread_id, admission.job_id
    sampled_goal_id = None
    owned = False
    while True:
        state, published = await runtime.store.goal_model_input(session_id, thread_id)
        if state is None:
            return False
        if sampled_goal_id != state.goal_id and (
            state.status == GoalStatus.budget_limited or (state.status == GoalStatus.active and state.token_budget is not None)
        ):
            owned = await _settle_budget(runtime, admission, state)
            sampled_goal_id = state.goal_id
            # 记账可能已触达限额，或等待期间目标已被替换。按最新控制事实发布。
            continue
        if not published:
            message = goal_state_message(state)
            key = f"{GOAL_STATE_SOURCE}:{state.control_revision}"
            if runtime._dispatcher.context_published(
                session_id, thread_id, message, source_id=GOAL_STATE_SOURCE, idempotency_key=key, context_mode="state",
            ) is None:
                await runtime._dispatcher.publish_context(
                    session_id, thread_id, message, source_id=GOAL_STATE_SOURCE, idempotency_key=key, context_mode="state",
                )
            if not runtime.store.confirm_goal_publication(session_id, thread_id, state):
                continue
        if state.status != GoalStatus.budget_limited or not owned:
            return False
        record = await run_sync_shielded(runtime._saver.execution_queue_record, session_id, thread_id, job_id)
        current, _ = await runtime.store.goal_model_input(session_id, thread_id)
        if current == state:
            return record.task_trigger == "goal"


def require_goal_revision_for_model_call(
    runtime: PersistentTaskRuntime, session_id: str, thread_id: str, *, model_call_id: str,
) -> tuple[str, int]:
    state = runtime.store.goal_model_state(session_id)
    if state is not None and state.status != "cleared":
        receipt = runtime._dispatcher.context_published(
            session_id, thread_id, goal_state_message(state), source_id=GOAL_STATE_SOURCE,
            idempotency_key=f"{GOAL_STATE_SOURCE}:{state.control_revision}", context_mode="state",
        )
        if receipt is not None and runtime._saver.runtime_input_consumption(
            session_id, thread_id, item_id=receipt.item_id, model_call_id=model_call_id,
            source_id=GOAL_STATE_SOURCE, source_revision=receipt.revision,
        ):
            return state.goal_id, state.control_revision
    raise GoalRequestRejected("当前 Goal 不存在或已变化；旧模型请求不能修改它")


async def _submit(runtime: PersistentTaskRuntime, goal: SessionGoalStateDTO,
                  message: PreparedInternalMessage, identity: str) -> None:
    key = f"goal:{goal.goal_id}:{identity}:{message.metadata['structured_prompt_kind']}"
    state = runtime.store.usage_state(goal.goal_id)
    dispatch = state.dispatch
    if dispatch is None or dispatch.idempotency_key != key:
        dispatch = TaskDispatchDTO(trigger_id=identity, idempotency_key=key, source_id=f"goal:{goal.goal_id}:state",
                                   revision=goal.revision, control_revision=goal.control_revision, message=message)
        runtime.store.record_dispatch(goal.goal_id, dispatch, runtime.clock())
    wakeup = runtime._dispatcher.submitted(goal.session_id, goal.thread_id, idempotency_key=key)
    if wakeup is None:
        if dispatch.message is None:
            raise RuntimeError("任务已记录投递，但原准入回执缺失")
        await runtime._dispatcher.submit(
            goal.session_id, goal.thread_id, dispatch.message, source_id=dispatch.source_id,
            idempotency_key=key, background=True,
            task_trigger="goal",
        )
        wakeup = runtime._dispatcher.submitted(goal.session_id, goal.thread_id, idempotency_key=key)
        if wakeup is None:
            raise RuntimeError("任务执行接受后缺少 durable wakeup")
    bind_execution(runtime, goal.goal_id, session_id=goal.session_id, thread_id=goal.thread_id,
                   job_id=wakeup.job_id, control_revision=dispatch.control_revision,
                   role="work")
    runtime.store.record_dispatch(goal.goal_id, dispatch.model_copy(update={"job_id": wakeup.job_id, "message": None}), runtime.clock())


def _metadata(goal: SessionGoalStateDTO) -> dict[str, object]:
    return {"goal_continuation": True, "goal_id": goal.goal_id, "goal_objective": goal.objective,
            "goal_control_revision": goal.control_revision}


async def _finish_execution(runtime: PersistentTaskRuntime, session_id: str, *, goal_id: str,
                            job_id: str, outcome: str, tokens: int, elapsed_seconds: int,
                            control_revision: int, work: bool = True) -> None:
    goals = runtime.goals
    goal = await goals.get(session_id)
    if goal is None or goal_id != goal.goal_id:
        runtime.store.settle_retired_goal(goal_id, job_id=job_id, tokens=tokens, elapsed_seconds=elapsed_seconds)
        return
    entry = goal.accounted_jobs.get(job_id)
    needs_stop = (
        work and outcome not in {"completed", "completed_empty"} and goal.control_revision == control_revision
        and not (entry is not None and entry.settled)
    )
    goal = await goals.account_job(session_id, job_id=job_id, tokens=tokens, elapsed_seconds=elapsed_seconds,
                                   goal_id=goal_id, close_time=True, settled=not needs_stop,
                                   expected_control_revision=control_revision)
    if goal is None:
        runtime.store.settle_retired_goal(goal_id, job_id=job_id, tokens=tokens, elapsed_seconds=elapsed_seconds)
        return
    if not needs_stop:
        return
    # 失败控制与用量归属仍在同一 owner；若并发编辑或已触达预算，原 CAS 不覆盖新状态。
    await goals.stop_for_execution(session_id, goal_id=goal.goal_id,
                                   expected_control_revision=control_revision, cancelled=outcome == "cancelled")
    if await goals.account_job(session_id, job_id=job_id, tokens=tokens, elapsed_seconds=elapsed_seconds,
                               goal_id=goal_id, close_time=True, settled=True, expected_control_revision=control_revision) is None:
        runtime.store.settle_retired_goal(goal_id, job_id=job_id, tokens=tokens, elapsed_seconds=elapsed_seconds)


def _can_recover_dispatch(dispatch: TaskDispatchDTO, goal: SessionGoalStateDTO) -> bool:
    message = dispatch.message
    return (message is not None and dispatch.control_revision == goal.control_revision
            and not (message.metadata.get("goal_budget_limited") or message.metadata.get("goal_objective_updated")))


async def _recover_execution(runtime: PersistentTaskRuntime, goal: SessionGoalStateDTO) -> tuple[bool, str | None]:
    """直接恢复冻结投递和执行引用，不沿 Goal 提示身份扫描整段历史。"""
    state = runtime.store.usage_state(goal.goal_id)
    dispatch = state.dispatch
    if dispatch is not None and dispatch.message is not None:
        accepted = runtime._dispatcher.submitted(goal.session_id, goal.thread_id, idempotency_key=dispatch.idempotency_key)
        if accepted is not None:
            bind_execution(runtime, goal.goal_id, session_id=goal.session_id, thread_id=goal.thread_id,
                job_id=accepted.job_id, control_revision=dispatch.control_revision,
                role="notice" if dispatch.message.metadata.get("goal_budget_limited") else "work")
            runtime.store.record_dispatch(goal.goal_id, dispatch.model_copy(update={"job_id": accepted.job_id, "message": None}), runtime.clock())
            state = runtime.store.usage_state(goal.goal_id)
    current_execution = False
    latest: tuple[datetime, str] | None = None
    for job_id, entry in state.accounted_jobs.items():
        reference = entry.execution
        if reference is None:
            continue
        is_current = reference.control_revision == goal.control_revision and reference.role == "work"
        if is_current:
            latest = max(latest or (reference.started_at, job_id), (reference.started_at, job_id))
        if entry.settled:
            continue
        progress, elapsed = await execution_sample(runtime, job_id, reference)
        if progress.outcome != "unknown" and reference.role == "work":
            await _finish_execution(runtime, goal.session_id, goal_id=goal.goal_id, job_id=job_id,
                outcome=progress.outcome, tokens=progress.total_tokens, elapsed_seconds=elapsed,
                control_revision=reference.control_revision)
        else:
            await runtime.goals.account_job(goal.session_id, goal_id=goal.goal_id, job_id=job_id,
                tokens=progress.total_tokens, elapsed_seconds=elapsed, close_time=progress.outcome != "unknown",
                settled=progress.outcome != "unknown", expected_control_revision=reference.control_revision)
        if progress.outcome == "unknown" and is_current:
            current_execution = True
    return current_execution, None if latest is None else latest[1]


async def process_goal_work(runtime: PersistentTaskRuntime, work: GoalWork) -> None:
    goals, jobs = runtime.goals, runtime.jobs
    if work.kind != "idle":
        owner = work.owner_id
        assert owner is not None
        entries = runtime.store.usage_state(owner, include_retired_goal=True).accounted_jobs
        if work.job is not None:
            entries = {work.job.job_id: entries[work.job.job_id]}
        for job_id, entry in entries.items():
            reference = entry.execution
            if reference is None or entry.settled:
                continue
            progress, elapsed = await execution_sample(runtime, job_id, reference)
            if progress.outcome == "unknown":
                continue
            await _finish_execution(runtime, work.session_id, goal_id=owner, job_id=job_id,
                outcome=progress.outcome, tokens=progress.total_tokens, elapsed_seconds=elapsed,
                control_revision=reference.control_revision, work=reference.role == "work")
        return

    async with runtime.action_admission() as admitted:
        if not admitted:
            return
        goal = await goals.get(work.session_id)
        if goal is None:
            return
        if not work.recovering and work.continuation_thread(goal) is None:
            return
        thread_id = goal.thread_id
        async with jobs.thread_input_admission(work.session_id, thread_id):
            recovered_job = None
            if work.recovering:
                # 首次准入等待该 Thread 接管，再区分存活中的执行和已经丢失的执行。
                running, recovered_job = await _recover_execution(runtime, goal)
                goal = await goals.get(work.session_id)
                if running or goal is None or work.continuation_thread(goal) != (work.session_id, thread_id):
                    return
            if not await jobs.permits_idle_input(work.session_id, thread_id):
                return
            staged = goal.dispatch
            resume_dispatch = work.recovering and staged is not None and _can_recover_dispatch(staged, goal)
            identity = (
                staged.trigger_id if resume_dispatch else work.job.job_id if work.job is not None
                else work.idle_trigger_id or recovered_job or f"idle:{goal.goal_id}:{goal.control_revision}"
            )

            async def dispatch(current: SessionGoalStateDTO) -> None:
                message = staged.message if resume_dispatch else continuation_message(current, metadata=_metadata(current))
                assert message is not None
                await _submit(runtime, current, message, identity)

            await goals.dispatch_if_current(
                work.session_id, identity, dispatch, goal_id=goal.goal_id,
                expected_control_revision=goal.control_revision,
            )


async def sample_goal_progress(runtime: PersistentTaskRuntime, session_id: str) -> tuple[GoalProgressSample, ...]:
    """控制请求前只采样；冻结由原 Goal owner 在 CAS 提交中完成。"""
    samples = []
    goal = await runtime.goals.get(session_id)
    if goal is None:
        return ()
    for job in await runtime.jobs.list(session_id=session_id):
        entry = goal.accounted_jobs.get(job.job_id)
        if entry is not None and entry.execution is not None and job.status.value in {"accepted", "queued", "running", "streaming"}:
            samples.append(GoalProgressSample(goal.goal_id, job.job_id,
                max(0, int((datetime.now(job.created_at.tzinfo) - job.created_at).total_seconds()))))
    return tuple(samples)
