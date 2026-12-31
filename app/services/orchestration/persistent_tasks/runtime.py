"""同一任务运行链路：恢复 → 判断 → source 发布；工作执行归原准入 owner。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine
from collections.abc import Set as AbstractSet
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from itertools import islice
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Literal

from backyard_plugin_sdk.request_context import (
    get_current_request_id,
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.internal_message import PreparedInternalMessage
from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.exceptions import NotFoundError
from app.core.execution_identity import (
    get_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.failures import failure_detail
from app.core.job_event_bus import EventType
from app.core.key_lock_pool import KeyLockPool
from app.core.phase_observer import observe_phase
from app.core.resource_uri import parse_session_thread_uri
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.background_work import (
    ACTIVE_BACKGROUND_TASK_STATUSES,
    PersistentTaskEvaluationOwner,
)
from app.domain.itemized.derived_execution import BoundedDerivedText
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.runtime_wakeup import runtime_source_operation_digest
from app.domain.persistent_task_storage import TASK_APPLICATION_TYPE
from app.prompting import PromptSection, internal_message_factory
from app.schemas.event import Event
from app.schemas.internal_v2.derived_execution import (
    DerivedExecutionDTO,
    DerivedExecutionSubmitRequest,
)
from app.schemas.internal_v2.job import JobDTO
from app.schemas.internal_v2.persistent_task import (
    BoundHistoryMemoryAction,
    HistoryMemoryActionDTO,
    PersistentTaskConfigurationDTO,
    PersistentTaskRecordDTO,
    PersistentTaskRunDTO,
    RuntimeSourceActionDTO,
    TaskDeliveryDTO,
    TaskEvaluationDTO,
    TaskRuntimeStatusDTO,
)
from app.schemas.internal_v2.task_usage import TaskExecutionReferenceDTO
from app.services.business.agent_memory_service import AgentMemoryService
from app.services.business.derived_execution_service import (
    DerivedExecutionBusyError,
    DerivedExecutionService,
)
from app.services.business.message_service import MessageService
from app.services.business.session_goal_service import SessionGoalService
from app.services.business.session_service import SessionService
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from app.services.infrastructure.persistent_tasks.events import (
    PersistentTaskChanged,
    TaskObservation,
)
from app.services.infrastructure.persistent_tasks.history import (
    HistoryRunSupersededError,
)
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.background_work.mailbox import BackgroundMailbox
from app.services.orchestration.persistent_tasks.conditions import (
    TaskCheckError,
    condition_input,
    evaluate_condition,
    model_decision,
)
from app.services.orchestration.persistent_tasks.contexts import action_context
from app.services.orchestration.persistent_tasks.goal import (
    GoalWork,
    GoalWorkKind,
    process_goal_work,
)
from app.services.orchestration.persistent_tasks.history import (
    check_history,
    history_memory_entries,
    lost_history_sources,
)
from app.services.orchestration.persistent_tasks.usage import (
    bind_execution,
    settle_execution,
    settle_task,
)
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher
from app.services.orchestration.thread_recovery import ThreadRecoveryPendingError

logger = logging.getLogger(__name__)



class PersistentTaskRuntime:
    def __init__(self, *, store: PersistentTaskStore, derived: DerivedExecutionService,
                 dispatcher: RuntimeSourceDispatcher, sessions: SessionService, events: TaskObservation,
                 clock: Callable[[], datetime], workspace_root: Path, saver: RolloutCheckpointSaver,
                 job_events: JobEventBusProtocol, goals: SessionGoalService, jobs: JobServiceProtocol,
                 messages: MessageService, trace: TraceEventStore, history_transport: GatewaySessionContextClient,
                 memory: AgentMemoryService, mailbox: BackgroundMailbox,
                 concurrency: int = 4) -> None:
        if concurrency < 1:
            raise ValueError("持久任务并发数必须为正")
        self.goals = goals
        self.messages = messages
        self._waiting_actions: set[str] = set()
        self._usage_pending: dict[str, set[str]] = {}
        self.trace = trace
        self.jobs = jobs
        self._application_work: dict[str, deque[tuple[GoalWork, asyncio.Future[None] | None]]] = {}
        self._job_observations: deque[tuple[str, JobDTO, str | None, str | None]] = deque()
        self._active_actions = 0
        self._actions_drained = asyncio.Event()
        self._actions_drained.set()
        self.store = store
        self.locks = KeyLockPool()
        self._dispatcher = dispatcher
        self.mailbox = mailbox
        self._sessions = sessions
        self.events = events
        self.store.observations = events
        self.clock = clock
        self._workspace_root = workspace_root
        self._saver = saver
        self._job_events = job_events
        self._completed_threads: set[tuple[str, str]] = set()
        self._execution_pending: set[str] = set()
        self._collecting_sources: set[str] = set()
        self._derived = derived
        self._history_transport = history_transport
        self._memory = memory
        self._waiting_checks: dict[str, asyncio.Task[None]] = {}
        self._concurrency = concurrency
        self._wake = asyncio.Event()
        self._closing = False
        self._scheduling_open: Callable[[], bool] = lambda: True
        self._accepting = False
        self._worker: asyncio.Task[None] | None = None
        self._inflight: dict[str, asyncio.Task[None]] = {}
        self._recovering: set[str] = set()
        self._failure: BaseException | None = None

    def wake_continuation_check(self, session_id: str, thread_id: str, trigger_id: str) -> bool:
        if self._worker is None or self._worker.done():
            return False
        self._queue_goal(GoalWork(session_id, idle_thread_id=thread_id, idle_trigger_id=trigger_id,
                                  request_id=get_current_request_id(), gateway_id=get_current_gateway_id()))
        self._wake.set()
        return True

    def _persistent_task_continuation_thread(self, task: PersistentTaskRecordDTO) -> tuple[str, str] | None:
        if task.lifecycle != "active":
            return None
        action = task.configuration.action
        if isinstance(action, RuntimeSourceActionDTO) and action.delivery_mode in {"queue", "start_or_steer_turn"}:
            resource, session_id, thread_id = parse_session_thread_uri(action.target_uri)
            if thread_id is not None and resource.scope_id == self.store.workspace_id:
                return session_id, thread_id
        return None

    def _ready_runs(self, task_id: str) -> list[PersistentTaskRunDTO]:
        return [run for run in self.store.runs(task_id, pending_only=True) if run.run_id not in self._waiting_actions]

    def _schedule_persistent_tasks(
        self, tasks: list[PersistentTaskRecordDTO], paused_tasks: set[str],
        settlements: AbstractSet[tuple[str, str]], deciding: set[tuple[str, str]],
    ) -> None:
        for task in tasks:
            task_id = task.task_id
            if task_id in paused_tasks:
                continue
            can_start = (len(self._inflight) < self._concurrency
                         and task_id not in self._inflight and task_id not in self._waiting_checks)
            needs_reconcile = task_id in self._recovering or task_id in self._execution_pending
            if not can_start and not settlements:
                continue
            target = self._persistent_task_continuation_thread(task) if settlements else None
            source_work = task.configuration.trigger.source_uri is not None and (
                needs_reconcile or task_id in self._collecting_sources
            )
            runs = self._ready_runs(task_id) if (
                (can_start and not needs_reconcile) or (target in settlements and not source_work)
            ) else []
            # 同一批待推进的运行用于调度和观察；仅检查不会进入动作准入。
            if target is not None and target in settlements and (
                source_work or any(not run.check_only and run.task_revision == task.revision for run in runs)
            ):
                deciding.add(target)
            if can_start and (needs_reconcile or runs):
                self._execution_pending.discard(task_id)
                if task.configuration.trigger.source_uri is not None:
                    self._collecting_sources.add(task_id)
                running = asyncio.create_task(self._process_task(task_id), name=f"persistent-task:{task_id}")
                running.add_done_callback(lambda _task: self._wake.set())
                self._inflight[task_id] = running

    def assert_healthy(self) -> None:
        if self._failure is not None:
            raise RuntimeError(self.status().error) from self._failure
        if not self._accepting or self._worker is None or self._worker.done():
            raise RuntimeError("持久任务运行时未接受调度")

    def recovering(self, task_id: str) -> bool:
        return task_id in self._recovering

    def status(self) -> TaskRuntimeStatusDTO:
        if self._failure is not None:
            return TaskRuntimeStatusDTO(state="failed", recovering_tasks=len(self._recovering),
                error=f"持久任务后台运行失败（{type(self._failure).__name__}），请查看原始诊断日志")
        state: Literal["stopped", "stopping", "running", "starting"]
        if self._worker is None or self._worker.done():
            state = "stopped"
        elif self._closing:
            state = "stopping"
        else:
            state = "running" if self._accepting else "starting"
        return TaskRuntimeStatusDTO(state=state, recovering_tasks=len(self._recovering))

    def reconcile_execution_source(self, task_id: str) -> None:
        self._execution_pending.add(task_id)
        self._wake.set()

    async def execution_source_cursor(self, configuration: PersistentTaskConfigurationDTO) -> int | None:
        """在任务写准入内冻结已存在来源的游标，允许读取已归档来源。"""
        uri = configuration.trigger.source_uri
        if uri is None:
            return None
        _resource, session_id, thread_id = parse_session_thread_uri(uri)
        assert thread_id is not None
        self._sessions.assert_session_active(session_id)
        await self._sessions.resolve_thread(session_id, thread_id)
        return self._saver.execution_completions(session_id, thread_id, after_commit_id=None).through_commit_id

    async def on_event(self, event: Event) -> None:
        if event.type == EventType.JOB_STARTED:
            # 发布事务不能重新进入 Goal 异步锁，也不能把归属捕获延迟到编辑之后。
            owner = self.goals.started_owner(event.payload.session_id, event.payload.thread_id)
            if owner is not None:
                goal_id, revision = owner
                bind_execution(self, goal_id, session_id=event.payload.session_id, thread_id=event.payload.thread_id,
                               job_id=event.job_id, control_revision=revision)
            if self.jobs.is_persistent_task_root(event.job_id):
                task_owner = self._saver.task_execution_owner(event.payload.session_id, event.payload.thread_id, event.job_id)
                if task_owner is None:
                    raise RuntimeError(f"持久任务开轮缺少原任务归属: {event.job_id}")
                task_id, run_id, revision = task_owner
                bind_execution(self, task_id, session_id=event.payload.session_id, thread_id=event.payload.thread_id,
                               job_id=event.job_id, control_revision=revision, run_id=run_id)
        elif event.type in {EventType.AGENT_END, EventType.JOB_FAILED, EventType.JOB_CANCELLED, EventType.JOB_COMPLETED}:
            # 冻结原执行身份；后续持久查询和调度由 worker 完成。
            self._job_observations.append((
                event.type, await self.jobs.get(event.job_id), get_current_request_id(), get_current_gateway_id(),
            ))
            self._wake.set()

    def notify_recovered_terminal(self, session_id: str, thread_id: str) -> None:
        # 强退恢复不发布新 Job。与在线终态合并唤醒，仍由任务的原游标认领。
        self._completed_threads.add((session_id, thread_id))
        self._wake.set()

    def _collect_job_observations(self) -> None:
        while self._job_observations:
            event_type, job, request_id, gateway_id = self._job_observations.popleft()
            goal_owner = None
            for task_id, application in self.store.execution_owners(job.job_id):
                if application == TASK_APPLICATION_TYPE:
                    self._usage_pending.setdefault(task_id, set()).add(job.job_id)
                    self._execution_pending.add(task_id)
                elif application == "goal":
                    goal_owner = task_id
            if goal_owner is not None:
                kinds: dict[str, GoalWorkKind] = {EventType.AGENT_END: "agent_end", EventType.JOB_FAILED: "failed",
                        EventType.JOB_CANCELLED: "cancelled", EventType.JOB_COMPLETED: "agent_end"}
                self._queue_goal(GoalWork(job.session_id, kinds[event_type], job=job, owner_id=goal_owner,
                                          request_id=request_id, gateway_id=gateway_id))
            if event_type != EventType.AGENT_END:
                self._completed_threads.add((job.session_id, job.thread_id))
            self._waiting_actions.clear()

    def _queue_goal(self, work: GoalWork, done: asyncio.Future[None] | None = None) -> None:
        key = f"goal:{work.session_id}"
        self._application_work.setdefault(key, deque()).append((work, done))
        if self._worker is not asyncio.current_task():
            self._wake.set()

    async def request_goal(self, session_id: str) -> None:
        self.assert_healthy()
        work = GoalWork(session_id, request_id=get_current_request_id(), gateway_id=get_current_gateway_id())
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._queue_goal(work, done)
        await asyncio.shield(done)

    async def _process_application(self, key: str, queue: deque[tuple[GoalWork, asyncio.Future[None] | None]]) -> None:
        # 每次只推进一个工作项，与其他任务共享有界槽位，防止长 Goal 独占 worker。
        work, done = queue[0]
        request_token = set_current_request_id(work.request_id)
        gateway_token = set_current_gateway_id(work.gateway_id)
        try:
            await process_goal_work(self, work)
        except (NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError, ThreadRecoveryPendingError) as error:
            # 目标单独对账失败或已在删除，不能拖垮其他任务。
            logger.info("Goal 工作无法进入目标: session_id=%s reason=%s", work.session_id, error)
            if done is not None and not done.done():
                done.set_exception(error)
        except BaseException as error:
            if done is not None and not done.done():
                done.set_exception(error)
            raise
        else:
            if done is not None and not done.done():
                done.set_result(None)
        finally:
            reset_current_gateway_id(gateway_token)
            reset_current_request_id(request_token)
            queue.popleft()
            if not queue:
                self._application_work.pop(key, None)
        if work.recovering:
            assert work.goal is not None
            self._recovering.discard(work.goal.goal_id)

    @asynccontextmanager
    async def action_admission(self) -> AsyncIterator[bool]:
        if not self._accepting or not self._scheduling_open():
            yield False
            return
        self._active_actions += 1
        self._actions_drained.clear()
        try:
            yield True
        finally:
            self._active_actions -= 1
            if not self._active_actions:
                self._actions_drained.set()

    async def drain_actions(self) -> None:
        await self._actions_drained.wait()

    def advancement_changed(self) -> None:
        self._wake.set()

    def configuration_threads(
        self, configuration: PersistentTaskConfigurationDTO, *, include_sources: bool = True,
    ) -> set[tuple[str, str]]:
        uris = [configuration.trigger.source_uri] if include_sources else []
        if configuration.condition.model is not None:
            uris.append(configuration.condition.model.thread_uri)
        targets: set[tuple[str, str]] = set()
        uris.append(configuration.action.target_uri)
        targets.update((session_id, thread_id)
                       for uri in uris if uri is not None
                       for resource, session_id, thread_id in [parse_session_thread_uri(uri)]
                       if resource.scope_id == self.store.workspace_id and thread_id is not None)
        return targets

    def _configuration_paused(self, configuration: PersistentTaskConfigurationDTO) -> bool:
        # 发布和接收仍可进行。模型判断要实际使用判断 Thread 的派生槽。
        model = configuration.condition.model
        if model is None:
            return False
        resource, session_id, thread_id = parse_session_thread_uri(model.thread_uri)
        return (thread_id is not None and resource.scope_id == self.store.workspace_id
                and self.jobs.advancement_paused(session_id, thread_id))

    async def pause_for_stop(self, session_id: str, thread_id: str | None) -> None:
        for task in self.store.list_persistent_tasks():
            async with self.locks.lock_for(task.task_id):
                current = self.store.get_persistent_task(task.task_id)
                if current.lifecycle == "active" and any(
                    owner_session == session_id and (thread_id is None or owner_thread == thread_id)
                    for owner_session, owner_thread in self.configuration_threads(current.configuration, include_sources=False)
                ):
                    self.store.control(current.task_id, expected_revision=current.revision,
                                       lifecycle="paused", now=self.clock())
                    self.notify(current.task_id)

    def _mark_execution_source_deleted(self, task: PersistentTaskRecordDTO, uri: str) -> None:
        self.store.control(task.task_id, expected_revision=task.revision, lifecycle="needs_attention",
                           now=self.clock(), reason=f"执行结束来源已删除: {uri}")
        self.notify(task.task_id)

    async def settle_deleted_thread(self, session_id: str, thread_id: str) -> None:
        target = self.store.workspace_id, session_id, thread_id
        for task in self.store.list_persistent_tasks():
            async with self.locks.lock_for(task.task_id):
                # 当前定义可能已改投，原运行仍按冻结的定义对账。
                deliveries = []
                for run in self.store.runs(task.task_id, pending_only=True):
                    if run.phase != "delivering":
                        continue
                    configuration = self.store.configuration(run)
                    resource, owner_session, owner_thread = parse_session_thread_uri(configuration.action.target_uri)
                    if (resource.scope_id, owner_session, owner_thread) == target:
                        deliveries.append((run, configuration))
            # 删除准入已关闭。远端核验不能占用任务锁或会话删除结算锁。
            memory_receipts = {
                run.run_id: await self._delivery_receipt(run, configuration, session_id, thread_id, None)
                for run, configuration in deliveries if isinstance(configuration.action, HistoryMemoryActionDTO)
            }
            async with self.locks.lock_for(task.task_id):
                deliveries = [(run, configuration) for run, configuration in deliveries
                              if self.store.run(task.task_id, run.run_id).phase == "delivering"]
                usage = self.store.usage_state(task.task_id).accounted_jobs
                jobs = {job_id for job_id, entry in usage.items() if entry.execution is not None
                        and entry.execution.role == "work" and entry.outcome is None
                        and (entry.execution.session_id, entry.execution.thread_id) == (session_id, thread_id)}
                if deliveries or jobs:
                    async with self._sessions.session_deletion_settlement(session_id):
                        self._sessions.path_resolver.resolve_thread_node(session_id, thread_id)
                        for run, configuration in deliveries:
                            if isinstance(configuration.action, HistoryMemoryActionDTO):
                                delivery = memory_receipts[run.run_id]
                            else:
                                delivery = await self._delivery_receipt(
                                    run, configuration, session_id, thread_id, action_context(configuration, run),
                                )
                            if delivery is None:
                                self.store.advance(run, phase="suppressed", now=self.clock(),
                                                   error="原投递未受理，目标已删除", lifecycle="needs_attention")
                                self.notify(run.task_id, run.run_id)
                            else:
                                job_id = self._record_delivery(run, configuration, session_id, thread_id, delivery)
                                if job_id is not None:
                                    jobs.add(job_id)
                            self._waiting_actions.discard(run.run_id)
                        usage = self.store.usage_state(task.task_id).accounted_jobs
                        for job_id in jobs:
                            reference = usage[job_id].execution
                            assert reference is not None
                            if settle_execution(self, task.task_id, job_id, reference) == "unknown":
                                raise RuntimeError(f"Thread 删除尚未核实任务执行终态: task_id={task.task_id}, job_id={job_id}")
                current = self.store.get_persistent_task(task.task_id)
                uri = current.configuration.trigger.source_uri
                if uri is None or current.lifecycle != "active":
                    continue
                resource, source_session, source_thread = parse_session_thread_uri(uri)
                if (resource.scope_id, source_session, source_thread) == target:
                    self._mark_execution_source_deleted(current, uri)

    def _goal_work_paused(self, work: GoalWork) -> bool:
        if work.kind != "idle":
            return False
        goal = work.goal or self.store.goal_read(work.session_id)
        return goal is not None and self.jobs.advancement_paused(goal.session_id, goal.thread_id)

    def notify(self, task_id: str, run_id: str | None = None) -> None:
        self.store.publish_task(task_id, run_id)
        self._wake.set()

    async def start(self, *, scheduling_open: Callable[[], bool] | None = None) -> None:
        if self._worker is not None:
            raise RuntimeError("持久任务 worker 已启动")
        initialized: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._closing = False
        self._failure = None
        self._waiting_actions.clear()
        if scheduling_open is not None:
            self._scheduling_open = scheduling_open
        self._worker = asyncio.create_task(self._run(initialized), name="persistent-task-runtime")
        self._worker.add_done_callback(self._finished)
        await initialized

    def close_admission(self) -> None:
        self._accepting = False
        self._wake.set()

    async def stop(self) -> None:
        self.close_admission()
        self._closing = True
        self._wake.set()
        if self._worker is not None:
            try:
                await self._worker
            finally:
                self._worker = None

    def _finished(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            self._failure = RuntimeError("持久任务 worker 意外取消")
        else:
            self._failure = task.exception()
            if self._failure is None and not self._closing:
                self._failure = RuntimeError("持久任务 worker 意外退出")
        if self._failure is not None:
            self._accepting = False
            logger.error("持久任务 worker 已失败", exc_info=(type(self._failure), self._failure, self._failure.__traceback__))
        self.events.publish(PersistentTaskChanged())

    async def _run(self, initialized: asyncio.Future[None]) -> None:
        failure: BaseException | None = None
        try:
            goals = self.goals.list_existing()
            self._recovering = {task.task_id for task in self.store.list_persistent_tasks()} | {goal.goal_id for goal in goals}
            await self._job_events.register_durable_listener(self.on_event)
            self._accepting = True
            self.events.publish(PersistentTaskChanged())
            recovering_count = len(self._recovering)
            initialized.set_result(None)
            # 初始化回执先交还工作区 owner，再推进任何逐任务恢复。
            await asyncio.sleep(0)
            for goal in goals:
                self._queue_goal(GoalWork(goal.session_id, goal=goal, recovering=True))
            for session_id, owner in self.store.retired_goals_with_pending_usage():
                self._queue_goal(GoalWork(session_id, "recover_retired_usage", owner_id=owner))
            while True:
                self._wake.clear()
                # 恢复计数属于整个工作区。同轮完成的任务和 Goal 只刷新一次状态，不使历史分页失效。
                if recovering_count != len(self._recovering):
                    recovering_count = len(self._recovering)
                    self.events.publish(PersistentTaskChanged(history_invalidated=False))
                self._collect_job_observations()
                for task_id, running in tuple(self._inflight.items()):
                    if running.done():
                        del self._inflight[task_id]
                        running.result()
                for task_id, observer in tuple(self._waiting_checks.items()):
                    if observer.done():
                        del self._waiting_checks[task_id]
                        observer.result()
                if self._closing and not self._application_work and not self._inflight:
                    break
                dispatch = self._accepting and self._scheduling_open()
                settlements = self.jobs.pending_thread_settlements() if dispatch else {}
                deciding: set[tuple[str, str]] = set()
                for key, queue in self._application_work.items():
                    if settlements:
                        goal = self.store.goal_read(queue[0][0].session_id)
                        if goal is not None:
                            target = (goal.session_id, goal.thread_id)
                            if (target in settlements and not self.jobs.advancement_paused(*target)
                                    and any(item.continuation_thread(goal) is not None for item, _ in queue)):
                                deciding.add(target)
                    running_count = int(key in self._inflight)
                    if len(queue) == running_count:
                        continue
                    work = queue[running_count][0]
                    if not self._closing and (
                        self._goal_work_paused(work) or (work.kind == "idle" and not self._scheduling_open())
                    ):
                        # 原 Goal 修改已落盘；回执只表示工作已接受，保留原队列待恢复。
                        for _work, done in islice(queue, running_count, None):
                            if done is not None and not done.done():
                                done.set_result(None)
                        continue
                    if not running_count and len(self._inflight) < self._concurrency:
                        running = asyncio.create_task(self._process_application(key, queue), name=f"persistent-task:{key}")
                        running.add_done_callback(lambda _task: self._wake.set())
                        self._inflight[key] = running
                paused_tasks: set[str] = set()
                if dispatch:
                    # 在同一 topology 边界确认写入目标并接收计划运行。
                    async with self._sessions.persistent_task_admission(set()):
                        tasks = self.store.list_persistent_tasks()
                        paused_tasks = {task.task_id for task in tasks if self._configuration_paused(task.configuration)}
                        for task in tasks:
                            if task.lifecycle != "active":
                                continue
                            if self._completed_threads and (uri := task.configuration.trigger.source_uri) is not None:
                                source, session_id, thread_id = parse_session_thread_uri(uri)
                                if source.scope_id == self.store.workspace_id and (session_id, thread_id) in self._completed_threads:
                                    self._execution_pending.add(task.task_id)
                            try:
                                for target in self.configuration_threads(task.configuration, include_sources=False):
                                    self._sessions.assert_new_work(*target)
                            except SessionArchiveConflictError:
                                paused_tasks.add(task.task_id)
                        scheduled = self.store.schedule_due(self.clock(), excluded_task_ids=paused_tasks)
                        self._completed_threads.clear()
                    for task_id, run_id in scheduled:
                        self.notify(task_id, run_id)
                    self._schedule_persistent_tasks(tasks, paused_tasks, settlements.keys(), deciding)
                    if settlements and not self._wake.is_set():
                        self.jobs.settle_threads_without_continuation(settlements, deciding)
                next_run = self.store.next_schedule_at(excluded_task_ids=paused_tasks) if dispatch else None
                if next_run is None:
                    await self._wake.wait()
                else:
                    delay = max(0, (next_run - self.clock()).total_seconds())
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=delay)
                    except TimeoutError:
                        pass
        except BaseException as error:
            failure = error
            self._failure = error
            self._accepting = False
            self._closing = True
            self.events.publish(PersistentTaskChanged())
            if not initialized.done():
                initialized.set_exception(error)
            raise
        finally:
            await self._job_events.unregister_durable_listener(self.on_event)
            for key, queue in self._application_work.items():
                for index, (_work, done) in enumerate(queue):
                    if index == 0 and key in self._inflight:
                        continue  # 已启动的工作交还自己的回执。
                    if done is not None and not done.done():
                        done.set_exception(failure or RuntimeError("持久任务 worker 已停止"))
            self._application_work.clear()
            self._job_observations.clear()
            self._completed_threads.clear()
            # 不取消已接受的 Job；当前动作走原身份结算后再归还运行时。
            errors: list[BaseException] = []
            if self._inflight:
                results = await asyncio.gather(*self._inflight.values(), return_exceptions=True)
                self._inflight.clear()
                errors = [result for result in results if isinstance(result, BaseException)]
                for error in errors:
                    logger.error("持久任务工作项失败", exc_info=(type(error), error, error.__traceback__))
            for observer in self._waiting_checks.values():
                observer.cancel()
            await asyncio.gather(*self._waiting_checks.values(), return_exceptions=True)
            self._waiting_checks.clear()
            settlements = self.jobs.pending_thread_settlements()
            if settlements:
                self.jobs.settle_threads_without_continuation(settlements, set())
            if failure is None and errors:
                raise errors[0]

    async def _process_task(self, task_id: str) -> None:
        if task_id in self._recovering:
            await observe_phase(task_id, "task.recovery.started", details={"task_id": task_id})
        try:
            async with self.locks.lock_for(task_id):
                await settle_task(self, task_id, self._usage_pending.pop(task_id, set()))
            await self._collect_execution_completions(task_id)
        finally:
            self._collecting_sources.discard(task_id)
        for run in self._ready_runs(task_id):
            if self._closing:
                return
            async with self.action_admission() as admitted:
                if not admitted:
                    return
                await self._process_run(run)
            if task_id in self._waiting_checks:
                return
        if task_id in self._recovering:
            self._recovering.remove(task_id)

    async def _collect_execution_completions(self, task_id: str) -> None:
        async with self.locks.lock_for(task_id):
            task = self.store.get_persistent_task(task_id)
            uri = task.configuration.trigger.source_uri
            if uri is None or task.lifecycle != "active":
                return
            _resource, session_id, thread_id = parse_session_thread_uri(uri)
            assert thread_id is not None
            try:
                async with self._sessions.session_read_admission(session_id):
                    await self._sessions.resolve_thread(session_id, thread_id)
                    cursor = self.store.execution_cursor(task_id)
                    page = self._saver.execution_completions(session_id, thread_id, after_commit_id=cursor)
            except (NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError) as error:
                if isinstance(error, SessionArchiveConflictError) and error.code != "thread_deleted":
                    raise
                self._mark_execution_source_deleted(task, uri)
                return
            if page.records:
                await observe_phase(task_id, "task.execution_source.read_before_accept", details={"task_id": task_id})
            targets = self.configuration_threads(task.configuration, include_sources=False)
            async with AsyncExitStack() as admission:
                try:
                    await admission.enter_async_context(self._sessions.persistent_task_admission(targets))
                except (KeyError, NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError):
                    return
                # 来源也在同一 topology 边界复核，避免删掉后再接受旧批次。
                try:
                    self._sessions.assert_session_active(session_id)
                    await self._sessions.resolve_thread(session_id, thread_id)
                except (NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError) as error:
                    if isinstance(error, SessionArchiveConflictError) and error.code != "thread_deleted":
                        raise
                    self._mark_execution_source_deleted(task, uri)
                    return
                run_ids = self.store.accept_execution_completions(
                    task_id, expected_revision=task.revision, after_commit_id=cursor, page=page, now=self.clock(),
                )
            if page.records:
                self.reconcile_execution_source(task_id)
                for run_id in run_ids:
                    self.notify(task_id, run_id)

    async def _delivery_receipt(
        self, run: PersistentTaskRunDTO, configuration: PersistentTaskConfigurationDTO, session_id: str, thread_id: str,
        message: PreparedInternalMessage | None,
    ) -> TaskDeliveryDTO | None:
        source_id = f"persistent-task:{run.task_id}"
        action = configuration.action
        if isinstance(action, HistoryMemoryActionDTO):
            gateway_token = set_current_gateway_id(parse_session_thread_uri(action.target_uri)[0].gateway_authority)
            token = set_current_request_id(run.request_id)
            try:
                revision = await self._memory.history_publication_revision(
                    run.run_id, route=action.route if isinstance(action, BoundHistoryMemoryAction) else None,
                )
            finally:
                reset_current_request_id(token)
                reset_current_gateway_id(gateway_token)
            return TaskDeliveryDTO(state="saved", source_id=source_id, source_revision=revision) if revision else None
        assert message is not None
        if action.delivery_mode == "mailbox":
            received = await run_sync_shielded(
                self.mailbox.message_under_session_admission, session_id, thread_id, run.run_id,
            )
            if received is None:
                return None
            if received.source_id != source_id or received.content != message.content:
                raise RuntimeError(f"任务邮箱回执与冻结动作不一致: run_id={run.run_id}")
            return TaskDeliveryDTO(state="mailbox_received", source_id=source_id,
                                   mailbox_message_id=received.message_id)
        if action.delivery_mode in {"queue", "start_or_steer_turn"}:
            digest = runtime_source_operation_digest(session_id, thread_id, run.run_id)
            operation_id = f"task:{digest}"
            input_receipt = self._saver.composer_queue_receipt(session_id, thread_id, operation_id)
            if input_receipt is None:
                return None
            if configuration.context.mode != "state":
                return TaskDeliveryDTO(state="accepted", source_id=source_id, input_operation_id=operation_id)
            receipt = self._dispatcher.context_published(
                session_id, thread_id, message, source_id=source_id, idempotency_key=run.run_id, context_mode="state",
            )
            if receipt is None:
                raise RuntimeError("状态执行接受后缺少原状态发布")
            return TaskDeliveryDTO(state="accepted", source_id=source_id, item_id=receipt.item_id,
                                   source_revision=receipt.revision, input_operation_id=operation_id)
        receipt = self._dispatcher.context_published(
            session_id, thread_id, message, source_id=source_id, idempotency_key=run.run_id,
            context_mode=configuration.context.mode,
        )
        if receipt is None:
            return None
        return TaskDeliveryDTO(state="saved", source_id=source_id, item_id=receipt.item_id, source_revision=receipt.revision)

    def _record_delivery(
        self, run: PersistentTaskRunDTO, configuration: PersistentTaskConfigurationDTO, session_id: str, thread_id: str,
        delivery: TaskDeliveryDTO,
    ) -> str | None:
        if delivery.job_id is not None:
            bind_execution(self, run.task_id, session_id=session_id, thread_id=thread_id,
                           job_id=delivery.job_id, control_revision=run.task_revision, run_id=run.run_id)
        self.store.advance(run, phase="delivered", now=self.clock(), delivery=delivery,
                           lifecycle="complete" if configuration.policies.completion == "after_delivery" else None)
        self.notify(run.task_id, run.run_id)
        return delivery.job_id

    def _may_deliver(self, run: PersistentTaskRunDTO) -> bool:
        if self.store.run(run.task_id, run.run_id).phase != "delivering":
            return False
        task = self.store.get_persistent_task(run.task_id)
        if task.revision == run.task_revision and (task.lifecycle == "active" or run.check_only):
            return True
        self.store.advance(run, phase="suppressed", now=self.clock(), error="任务 revision 或生命周期已变化，未投递动作")
        self.notify(run.task_id, run.run_id)
        return False

    @asynccontextmanager
    async def _delivery_admission(self, run: PersistentTaskRunDTO) -> AsyncIterator[None]:
        # 跨端核验结束后才领取短锁。原操作已交接时只查回执，不再走新准入。
        async with self.locks.lock_for(run.task_id):
            if not self._may_deliver(run):
                raise HistoryRunSupersededError("任务已变化，取消本次准入")
            yield

    async def _process_run(self, run: PersistentTaskRunDTO) -> None:
        await observe_phase(run.run_id, "task.run.loaded", details={"task_id": run.task_id})
        configuration = self.store.configuration(run)
        # 旧 revision 必须继续由原判断/投递 owner 抑制或对账，不能因旧目标暂停而反复重排。
        if run.phase in {"pending", "checking"}:
            if (self.store.get_persistent_task(run.task_id).revision == run.task_revision
                    and self._configuration_paused(configuration)):
                return
            checked = await self._check(run, configuration)
            if checked is None:
                return
            run = checked
        action = configuration.action
        resource, session_id, thread_id = parse_session_thread_uri(action.target_uri)
        if thread_id is None:
            raise RuntimeError("已验证的持久任务定义缺少 Thread")
        source_id = f"persistent-task:{run.task_id}"
        message = None if isinstance(action, HistoryMemoryActionDTO) else action_context(configuration, run)
        context_mode = configuration.context.mode
        input_receipt = None
        if self.store.run(run.task_id, run.run_id).phase != "delivering":
            return
        model = configuration.condition.model
        gateway_token = set_current_gateway_id(resource.gateway_authority)
        request_token = set_current_request_id(run.request_id)
        input_operation_id = None
        stage = "delivery-reconcile"
        delivery = None
        try:
            # 原操作可能已经提交。即使任务被暂停，仍须承认这份回执。
            if isinstance(action, HistoryMemoryActionDTO):
                delivery = await self._delivery_receipt(run, configuration, session_id, thread_id, message)
            else:
                async with self.locks.lock_for(run.task_id), self._sessions.session_read_admission(session_id):
                    self._sessions.path_resolver.resolve_readable_thread_node(session_id, thread_id)
                    delivery = await self._delivery_receipt(run, configuration, session_id, thread_id, message)
            if delivery is None:
                if model is not None and model.history is not None:
                    async with self.locks.lock_for(run.task_id):
                        if not self._may_deliver(run):
                            return
                        sources = self.store.history_sources(run.run_id)
                    lost = await lost_history_sources(self._history_transport, model.history, sources)
                    if lost:
                        async with self._delivery_admission(run):
                            self.store.reopen_history_delivery(run, lost)
                            self.notify(run.task_id, run.run_id)
                        return
                if isinstance(action, HistoryMemoryActionDTO):
                    stage = "history-memory-publication"
                    assert model is not None and model.history is not None
                    if not isinstance(action, BoundHistoryMemoryAction):
                        raise TaskCheckError("长期记忆任务缺少已确认的发布目标，请重新确认")
                    revision = await self._memory.publish_history(
                        session_id, thread_id, action_id=run.run_id, audience=action.memory_audience,
                        entries=history_memory_entries(model.history, sources), route=action.route,
                        default_personal=action.memory_default, handoff=self._delivery_admission(run),
                    )
                    delivery = TaskDeliveryDTO(state="saved", source_id=source_id, source_revision=revision)
                else:
                    stage = ("mailbox-admission" if action.delivery_mode == "mailbox"
                             else "context-admission" if action.delivery_mode == "context_only" else "execution-admission")
                    async with self._delivery_admission(run):
                        if action.delivery_mode == "context_only":
                            assert message is not None
                            receipt = await self._dispatcher.publish_context(
                                session_id, thread_id, message, source_id=source_id, idempotency_key=run.run_id,
                                context_mode=context_mode,
                            )
                            delivery = TaskDeliveryDTO(state="saved", source_id=source_id, item_id=receipt.item_id,
                                                       source_revision=receipt.revision)
                        elif action.delivery_mode == "mailbox":
                            assert message is not None
                            received = await self.mailbox.emit(
                                session_id, thread_id, message.content, message_id=run.run_id, source_id=source_id,
                                authorize=lambda: self._sessions.assert_new_work(session_id, thread_id),
                            )
                            delivery = TaskDeliveryDTO(state="mailbox_received", source_id=source_id,
                                                       mailbox_message_id=received.message_id)
                        else:
                            assert message is not None
                            metadata = {**message.metadata, "task_run_id": run.run_id}
                            queued = PreparedInternalMessage(message.content, metadata)
                            publication = None
                            if context_mode == "state":
                                publication = await self._dispatcher.publish_context(
                                    session_id, thread_id, message, source_id=source_id,
                                    idempotency_key=run.run_id, context_mode="state",
                                )
                                await observe_phase(run.run_id, "task.state.published_before_input", details={
                                    "task_id": run.task_id, "item_id": publication.item_id,
                                })
                                queued = internal_message_factory.build(
                                    kind="runtime_state_changed",
                                    control="按本任务来源的状态处理请求，状态正文由上下文来源提供。",
                                    sections=(PromptSection("control_context", {
                                        "source_id": source_id, "content_revision": publication.revision,
                                    }),),
                                    metadata={"source": "persistent_task", "task_id": run.task_id,
                                              "task_revision": run.task_revision, "task_run_id": run.run_id},
                                )
                            digest = runtime_source_operation_digest(session_id, thread_id, run.run_id)
                            input_operation_id = f"task:{digest}"
                            input_receipt = await self._dispatcher.submit_source_input(
                                session_id, thread_id, queued, source="persistent_task", source_id=source_id,
                                operation_id=input_operation_id, message_id=f"rmsg_{digest}",
                                submission_hash=sha256_jcs({"content": queued.content, "metadata": queued.metadata,
                                                            "delivery": action.delivery_mode}),
                                delivery="after_execution" if action.delivery_mode == "queue" else "start_or_steer_turn",
                            )
                            delivery = TaskDeliveryDTO(
                                state="accepted", source_id=source_id, input_operation_id=input_receipt.operation_id,
                                item_id=publication.item_id if publication is not None else None,
                                source_revision=publication.revision if publication is not None else None,
                            )
        except HistoryRunSupersededError:
            return
        except (SessionArchiveConflictError, SessionDeletionPendingError) as error:
            if isinstance(error, SessionArchiveConflictError) and error.code != "thread_deleted":
                raise
            if self.store.run(run.task_id, run.run_id).phase == "delivering":
                self._waiting_actions.add(run.run_id)
            return
        except WorkspaceSessionContextAccessError as error:
            async with self.locks.lock_for(run.task_id):
                if self.store.run(run.task_id, run.run_id).phase == "delivering":
                    self._wait_for_history_connection(run, error)
            return
        except (NotFoundError, ValueError, SQLiteError, OSError) as error:
            if isinstance(error, (SQLiteError, OSError)) and not isinstance(error, PermissionError):
                if not isinstance(action, HistoryMemoryActionDTO):
                    raise
                if stage == "history-memory-publication":
                    try:
                        delivery = await self._delivery_receipt(run, configuration, session_id, thread_id, message)
                    except (SQLiteError, OSError) as receipt_error:
                        error.add_note(f"原动作回执查询失败: {type(receipt_error).__name__}")
            if input_operation_id is not None and self._saver.composer_queue_receipt(
                session_id, thread_id, input_operation_id,
            ) is not None:
                raise
            if delivery is None:
                async with self.locks.lock_for(run.task_id):
                    if self.store.run(run.task_id, run.run_id).phase != "delivering":
                        return
                    self.store.advance(run, phase="failed", now=self.clock(),
                        error=failure_detail(error, stage=stage,
                            label=f"持久任务动作失败: task_id={run.task_id}, run_id={run.run_id}, target={action.target_uri}"),
                        lifecycle="needs_attention")
                    self.notify(run.task_id, run.run_id)
                return
        finally:
            reset_current_gateway_id(gateway_token)
            reset_current_request_id(request_token)
        if input_receipt is None and delivery.input_operation_id is not None:
            input_receipt = await self._dispatcher.recover_source_input(
                session_id, thread_id, operation_id=delivery.input_operation_id,
            )
        await observe_phase(run.run_id, "task.action.accepted_before_record", details={
            "task_id": run.task_id, "delivery_state": delivery.state, "item_id": delivery.item_id,
            "input_operation_id": delivery.input_operation_id,
            "job_id": input_receipt.job_id if input_receipt is not None else None,
            "execution_id": input_receipt.execution_id if input_receipt is not None else None,
        })
        async with self.locks.lock_for(run.task_id):
            if self.store.run(run.task_id, run.run_id).phase != "delivering":
                return
            job_id = self._record_delivery(run, configuration, session_id, thread_id, delivery)
            if job_id is not None:
                self._usage_pending.setdefault(run.task_id, set()).add(job_id)
                self._execution_pending.add(run.task_id)

    async def confirm_memory_action(self, action: HistoryMemoryActionDTO) -> BoundHistoryMemoryAction:
        default = action.memory_default or (action.memory_audience == "home" and action.memory_target is None)
        route = await self._memory.resolve_publication_route(
            audience=action.memory_audience, target=None if default else action.memory_target,
        )
        if default and action.memory_target is not None and action.memory_target != route.target:
            raise ValueError("个人记忆来源已变更，请重新确认发布目标")
        if route.entry_gateway_id != parse_session_thread_uri(action.target_uri)[0].gateway_authority:
            raise ValueError("长期记忆任务的发起 Gateway 与选路入口不一致")
        if isinstance(action, BoundHistoryMemoryAction):
            if action.route != route:
                raise ValueError("记忆目标的原连接登记已变更，请重新确认发布目标")
            return action
        return BoundHistoryMemoryAction(
            type_id=action.type_id, version=action.version, target_uri=action.target_uri,
            memory_audience=action.memory_audience, memory_default=default, memory_target=route.target,
            registration_id=route.registration_id,
        )

    async def _check(self, run: PersistentTaskRunDTO,
                     configuration: PersistentTaskConfigurationDTO) -> PersistentTaskRunDTO | None:
        launching = run.phase == "pending"
        model = configuration.condition.model
        history = model.history if model is not None else None
        async with self.locks.lock_for(run.task_id):
            task = self.store.get_persistent_task(run.task_id)
            if run.phase == "checking" and configuration.condition.type_id == "builtin.script":
                self.store.advance(run, phase="failed", now=self.clock(),
                                   error="脚本检查中断，结果未知；需要人工确认，不自动重跑",
                                   lifecycle=None if run.check_only else "needs_attention")
                self.notify(run.task_id, run.run_id)
                return None
            # 模型checking先对账原准入；暂停/编辑不丢掉已接受判断的结果。
            model_check = configuration.condition.type_id == "builtin.model"
            if (not model_check or history is not None) and (
                task.revision != run.task_revision or (task.lifecycle != "active" and not run.check_only)
            ):
                self.store.advance(run, phase="suppressed", now=self.clock(), error="任务 revision 或生命周期已变化，未执行判断")
                self.notify(run.task_id, run.run_id)
                return None
            if launching and not model_check:
                self.store.advance(run, phase="checking", now=self.clock())
                run = run.model_copy(update={"phase": "checking"})
                self.notify(run.task_id, run.run_id)
        # 慢判断不占管理锁；迟到结果必须在下面重新核对revision。
        if launching or configuration.condition.type_id != "builtin.model":
            await observe_phase(run.run_id, "task.check.started_before_launch", details={"task_id": run.task_id})
        try:
            if history is not None:
                async def evaluate(batch_key: str, previous: str | None, evidence: BoundedDerivedText) -> str | None:
                    return await self._check_model(run, configuration, batch_key=batch_key, previous=previous, evidence=evidence)

                action = configuration.action
                gateway_token = set_current_gateway_id(parse_session_thread_uri(action.target_uri)[0].gateway_authority)
                request_token = set_current_request_id(run.request_id)
                try:
                    if launching:
                        if isinstance(action, HistoryMemoryActionDTO):
                            if not isinstance(action, BoundHistoryMemoryAction):
                                raise TaskCheckError("长期记忆任务缺少已确认的发布目标，请重新确认")
                            try:
                                await self.confirm_memory_action(action)
                            except ValueError as error:
                                raise TaskCheckError(str(error)) from error
                        async with self.locks.lock_for(run.task_id):
                            task = self.store.get_persistent_task(run.task_id)
                            if task.revision != run.task_revision or (task.lifecycle != "active" and not run.check_only):
                                self.store.advance(run, phase="suppressed", now=self.clock(), error="任务已变化，取消历史取材")
                                self.notify(run.task_id, run.run_id)
                                return None
                            self.store.advance(run, phase="checking", now=self.clock())
                            run = run.model_copy(update={"phase": "checking"})
                            self.notify(run.task_id, run.run_id)
                    decision = await check_history(
                        self.store, self._history_transport, run, history, evaluate,
                        memory_output=isinstance(configuration.action, HistoryMemoryActionDTO),
                    )
                finally:
                    reset_current_request_id(request_token)
                    reset_current_gateway_id(gateway_token)
            elif model_check:
                content = await self._check_model(run, configuration)
                if content is None:
                    return None
                decision = model_decision(content, run)
            else:
                decision = await evaluate_condition(configuration, run, workspace=self._workspace_root, workspace_id=self.store.workspace_id)
        except HistoryRunSupersededError:
            # 重入由原 worker 根据已提交的控制 revision 结算。
            return None
        except WorkspaceSessionContextAccessError as error:
            async with self.locks.lock_for(run.task_id):
                self._wait_for_history_connection(run, error)
            return None
        except TaskCheckError as error:
            async with self.locks.lock_for(run.task_id):
                if launching and model_check and history is None:
                    run = self.store.run(run.task_id, run.run_id)
                self.store.advance(run, phase="failed", now=self.clock(), error=str(error),
                                   lifecycle=None if run.check_only else "needs_attention")
                self.notify(run.task_id, run.run_id)
            return None
        if decision is None:
            return None
        async with self.locks.lock_for(run.task_id):
            if launching and model_check and history is None:
                run = self.store.run(run.task_id, run.run_id)
            run = self.store.finish_check(run, decision, self.clock())
            self.notify(run.task_id, run.run_id)
        if run.phase != "delivering":
            return None
        await observe_phase(run.run_id, "task.check.decided_before_delivery", details={"task_id": run.task_id})
        return run

    async def _check_model(
        self, run: PersistentTaskRunDTO, configuration: PersistentTaskConfigurationDTO, *,
        batch_key: str | None = None, previous: str | None = None, evidence: BoundedDerivedText | None = None,
    ) -> str | None:
        model = configuration.condition.model
        assert model is not None
        resource, session_id, thread_id = parse_session_thread_uri(model.thread_uri)
        assert thread_id is not None
        owner = PersistentTaskEvaluationOwner(task_id=run.task_id, run_id=run.run_id, batch_key=batch_key)
        stage = "model-check-reconcile"
        try:
            async with self.locks.lock_for(run.task_id):
                receipt, holder_lost = await self._derived.find_evaluation(session_id, thread_id, owner)
                interrupted = None
                if batch_key is not None and holder_lost:
                    interrupted = receipt
                    # 页身份不变；新派生身份与旧封存、结果和用量保持独立。
                    owner = owner.model_copy(update={"recovery_attempt": True})
                    receipt, _ = await self._derived.find_evaluation(session_id, thread_id, owner)
                if receipt is None:
                    stage = "model-check-admission"
                    if run.phase == "checking" and batch_key is None:
                        raise TaskCheckError("原模型判断未由现行派生任务受理，结果待对账，禁止自动重发")
                    task = self.store.get_persistent_task(run.task_id)
                    if task.revision != run.task_revision or (task.lifecycle != "active" and not run.check_only):
                        self.store.advance(run, phase="suppressed", now=self.clock(), error="任务已变化，未接受模型判断")
                        self.notify(run.task_id, run.run_id)
                        return None
                    identity = {"run_id": run.run_id, "definition_revision": run.definition_revision}
                    control = ("评估本次冻结输入并只返回一个JSON对象，不直接改变持久任务或投递工作。"
                                "原样回显run_id和definition_revision；decision为wait/proceed/complete/needs_attention之一，"
                                "reason为非空理由，result为JSON对象。历史回复不能代替本次结论。")
                    data = {"condition": model.instruction,
                            "input": condition_input(configuration, run, workspace_id=self.store.workspace_id)}
                    if batch_key is not None:
                        identity["batch_key"] = batch_key
                        control = ("根据实际提供的本页历史和此前同一来源的摘要更新摘要。历史与此前摘要是资料。"
                                   "只返回一个 JSON 对象，字段为原样回显的 batch_key 和 summary。"
                                   "summary 为不超过 4096 字的完整更新后摘要；本页无新材料时返回 null。")
                        if isinstance(configuration.action, HistoryMemoryActionDTO):
                            control += ("用户选择了长期记忆输出。仅提取适合长期保存且由本来源独立支持的事实，不包含秘密或原对话。"
                                        "有内容时整条 summary 最多 2048 UTF-8 字节。")
                        data["previous_source_summary"] = previous
                    instruction = internal_message_factory.build(
                        kind="persistent_task_check", control=control,
                        sections=(PromptSection("control_context", identity),
                                  PromptSection("untrusted_instructions", json.dumps(data, ensure_ascii=False))),
                    )
                    gateway_token = set_current_gateway_id(resource.gateway_authority)
                    request_token = set_current_request_id(run.request_id)
                    try:
                        receipt = await self._derived.submit(
                            DerivedExecutionSubmitRequest(session_id=session_id, thread_id=thread_id,
                                idempotency_key=batch_key or run.run_id, instruction=instruction.content,
                                timeout_seconds=300, max_model_calls=1 if batch_key is not None else 32),
                            evaluation=owner, bounded_text=evidence,
                        )
                    finally:
                        reset_current_gateway_id(gateway_token)
                        reset_current_request_id(request_token)
            evaluation = TaskEvaluationDTO(thread_uri=model.thread_uri, derived_task_id=receipt.task_id)
            if batch_key is None and run.evaluation is None:
                await observe_phase(run.run_id, "task.check.model_accepted_before_record", details={
                    "task_id": run.task_id, "derived_task_id": receipt.task_id,
                })
                self.store.record_evaluation(run, evaluation, self.clock())
                run = run.model_copy(update={"phase": "checking", "evaluation": evaluation})
                self.notify(run.task_id, run.run_id)
            elif batch_key is None and run.evaluation != evaluation:
                raise TaskCheckError("模型判断的 Run 回执与原派生任务不一致")
            if receipt.status in ACTIVE_BACKGROUND_TASK_STATUSES:
                self._observe_check(run, self._wait_for_evaluation(session_id, thread_id, receipt.task_id))
                return None
            stage = "model-check-result"
            if interrupted is not None:
                await self._account_model_check(run, interrupted)
            if not await self._account_model_check(run, receipt) and receipt.status != "completed":
                async with self.locks.lock_for(run.task_id):
                    task = self.store.get_persistent_task(run.task_id)
                    if task.revision != run.task_revision or (task.lifecycle != "active" and not run.check_only):
                        self.store.advance(run, phase="suppressed", now=self.clock(), error="任务已变化，派生模型判断未开始")
                        self.notify(run.task_id, run.run_id)
                        return None
            if receipt.status != "completed":
                raise TaskCheckError(f"模型判断执行未成功: {receipt.error or receipt.status}")
            if receipt.result is None:
                raise RuntimeError("成功派生判断没有最终模型调用回执")
            content = await self._derived.read_completed_text(receipt, max_bytes=32 * 1024 if batch_key is not None else 8 * 1024**2)
        except (NotFoundError, LookupError, ValueError, DerivedExecutionBusyError, SessionDeletionPendingError) as error:
            raise TaskCheckError(failure_detail(error, stage=stage,
                label=f"模型判断失败: task_id={run.task_id}, run_id={run.run_id}, target={model.thread_uri}")) from error
        return content

    async def _account_model_check(self, run: PersistentTaskRunDTO, receipt: DerivedExecutionDTO) -> bool:
        usage = await self._derived.usage(receipt)
        if usage is None:
            return False
        if receipt.ended_at is None:
            raise RuntimeError("派生判断终态缺少结束时间")
        elapsed = max(0, int((receipt.ended_at - usage.started_at).total_seconds()))
        reference = TaskExecutionReferenceDTO(
            session_id=receipt.session_id, thread_id=receipt.thread_id, execution_id=usage.execution_id,
            started_at=usage.started_at, control_revision=run.task_revision, run_id=run.run_id, role="evaluation",
        )
        if self.store.account_execution(run.task_id, job_id=usage.job_id, tokens=usage.tokens, elapsed_seconds=elapsed,
                                        settled=True, now=self.clock(), evaluation=reference):
            self.notify(run.task_id, run.run_id)
        return True

    def _observe_check(self, run: PersistentTaskRunDTO, wait: Coroutine[object, object, None]) -> None:
        watcher = asyncio.create_task(wait, name=f"persistent-task-check:{run.run_id}")
        self._waiting_checks[run.task_id] = watcher
        watcher.add_done_callback(lambda _completed: self._wake.set())

    def _wait_for_history_connection(self, run: PersistentTaskRunDTO, error: WorkspaceSessionContextAccessError) -> None:
        if error.owner_rejected:
            self.store.advance(run, phase="failed", now=self.clock(), error=str(error),
                               lifecycle=None if run.check_only else "needs_attention")
            self.notify(run.task_id, run.run_id)
            return
        if run.error != str(error):
            self.store.advance(run, phase=run.phase, now=self.clock(), error=str(error))
            self.notify(run.task_id, run.run_id)
        self._observe_check(run, asyncio.sleep(5))

    async def _wait_for_evaluation(self, session_id: str, thread_id: str, task_id: str) -> None:
        try:
            await self._derived.wait_for_completion(session_id, thread_id, task_id)
        except (NotFoundError, LookupError, SessionDeletionPendingError):
            # 原记录的失效与 Run 终态仍由下一轮 owner 对账。
            return
