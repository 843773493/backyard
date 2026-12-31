from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from collections.abc import Set as AbstractSet
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    nullcontext,
)
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

if TYPE_CHECKING:
    from app.services.orchestration.thread_recovery import ThreadRecovery

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.request_context import (
    get_current_request_id,
    set_current_request_id,
)

from app.abstractions.execution_queue import (
    ExecutionQueueClaimProtocol,
    ExecutionQueueLoad,
    ExecutionQueueProtocol,
    QueuedModelWait,
)
from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_executor import (
    JobExecutorProtocol,
    JobInputOwnerProtocol,
    JobPreparation,
)
from app.abstractions.job_service import ThreadNotIdleError
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.abstractions.turn_terminal_status import TurnTerminalStatusWriter
from app.core.exceptions import NotFoundError
from app.core.execution_identity import get_current_gateway_id, set_current_gateway_id
from app.core.execution_pause import ExecutionPause
from app.core.failures import execution_failure_message, public_error, report_failure
from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import EventType
from app.core.key_lock_pool import KeyLockPool
from app.core.session_interrupt_state import (
    JobInterrupt,
    SessionInterruptState,
    current_job_interrupt,
)
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.session_subtree_delete import SubtreeDeleteWaitTimeout
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import (
    DISPATCH_REJECTED,
    ExecutionAdmission,
    ExecutionBinding,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import (
    ComposerPendingRecord,
    ComposerQueueInput,
    ComposerQueueReceipt,
    ExecutionQueueInput,
    ExecutionQueuePause,
    ExecutionQueueRecord,
    ExecutionQueueStart,
    QueueOrderConflictError,
)
from app.domain.session_stop import SessionStopPolicy, ThreadInterruptBinding
from app.schemas.internal_v2.common import ControlAction, JobStatus, RunMode
from app.schemas.internal_v2.execution_control import ThreadExecutionControlDTO
from app.schemas.internal_v2.job import (
    JobControlRequest,
    JobControlResponseDTO,
    JobDispatchSnapshotDTO,
    JobDTO,
    StepDTO,
)
from app.schemas.internal_v2.message import AttachmentRef
from app.schemas.internal_v2.pending_request import (
    PendingModelWaitDTO,
    PendingRequestDTO,
    PendingRequestListDTO,
    PendingRequestSummaryListDTO,
    PendingRequestWithdrawalDTO,
    QueueDispatchBoundary,
    QueueDispatchPolicy,
)
from app.services.business.job.control_service import (
    JobControlService,
    ThreadControlFrame,
)
from app.services.business.job.input_admission import ThreadInputAdmission
from app.services.business.job.lifecycle import (
    HEARTBEAT_TRACKED_JOB_STATUSES,
    PAUSABLE_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    transition_job_status,
)
from app.services.business.job.pending_queue import (
    JobPendingQueue,
    QueueEntry,
)
from app.services.business.job.pending_request_controller import PendingJob
from app.services.business.job.pending_request_service import (
    JobPendingRequestService,
)
from app.services.business.job.runtime_state import JobRuntimeState
from app.services.business.message_display import project_message_for_display

T = TypeVar("T")
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _QueueRetry:
    timer: asyncio.TimerHandle
    unsubscribe: Callable[[], None] | None

    def cancel(self) -> None:
        self.timer.cancel()
        if self.unsubscribe is not None:
            self.unsubscribe()


class QueueWriteAdmission(Protocol):
    def __call__(
        self, session_id: str, /, *, thread_id: str | None = None,
    ) -> AbstractAsyncContextManager[None]: ...


class JobAdmissionClosedError(RuntimeError):
    """Workspace API 正在排空时拒绝创建新的 Job。"""


class JobIdleTimeoutError(TimeoutError):
    """Job 在允许的空闲时间内没有真实进展。"""


class JobStartupTimeoutError(TimeoutError):
    """Job 已进入 running 但在启动预算内没有进入 AgentLoop。"""


def _is_progress_step(step: str) -> bool:
    """只有可观察的模型或工具事件才算真实进展；生命周期通知不算。"""
    return step == "model" or step == "model_failed" or step.startswith("tool:")


@dataclass(frozen=True, slots=True)
class JobDrainBlocker:
    job_id: str
    session_id: str
    thread_id: str
    status: JobStatus
    phase: str | None
    tool_names: tuple[str, ...]


@dataclass
class JobState:
    job_id: str
    session_id: str
    thread_id: str
    message: str
    message_id: str
    message_created_at: str
    execution_binding: ExecutionBinding
    agent_id: str
    status: JobStatus
    message_metadata: dict[str, object] = field(default_factory=dict)
    attachments: list[AttachmentRef] = field(default_factory=list)
    # 请求级注入的真实 gateway_id；job 是独立执行根，MUST 显式携带。
    gateway_id: str | None = None
    # 请求级注入的权威 request_id（X-Request-ID）；job 是独立执行根，
    # MUST 显式携带创建请求的 request_id，MUST NOT 在 job 内部补造第二个。
    request_id: str | None = None
    resume_checkpoint_id: str | None = None
    restoring_execution: bool = False
    progress: int = 0
    current_step: str | None = None
    error_message: str | None = None
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    ended_at: datetime | None = None
    task: asyncio.Task | None = None
    execution_task: asyncio.Task | None = None
    execution_pause: ExecutionPause = field(default_factory=ExecutionPause)
    steps: list[StepDTO] = field(default_factory=list)
    queue_dispatch_policy: QueueDispatchPolicy | None = None
    queue_record: ExecutionQueueRecord | None = None
    queue_claim: ExecutionQueueClaimProtocol | None = None
    queue_dispatch_boundary: QueueDispatchBoundary | None = None
    user_interrupt: JobInterrupt = field(default_factory=JobInterrupt)
    internal_reservation: bool = False
    cancellation_reason: str | None = None
    preserve_pause_on_exit: bool = False
    started_dispatch: JobDispatchSnapshotDTO | None = None
    preparation: JobPreparation | None = None

    async def close_claim(self) -> None:
        if self.preparation is not None:
            self.preparation.release()
            self.preparation = None
        if self.queue_claim is not None:
            await self.queue_claim.close()
            self.queue_claim = None


class JobService:
    def __init__(
        self,
        *,
        job_event_bus: JobEventBusProtocol,
        job_executor: JobExecutorProtocol,
        execution_queue_service: ExecutionQueueProtocol | None = None,
        thread_recovery: ThreadRecovery | None = None,
        session_lifecycle_guard: Callable[[str], None],
        new_execution_guard: Callable[[str, str | None], None] | None = None,
        queue_write_admission: QueueWriteAdmission | None = None,
        job_idle_timeout_seconds: float = 600.0,
        job_idle_timeout_seconds_provider: Callable[[], float] | None = None,
        job_startup_timeout_seconds: float = 30.0,
        job_finalization_grace_seconds: float | None = None,
        execution_cancel_timeout_seconds: float = 5.0,
        terminal_status_writer: TurnTerminalStatusWriter | None = None,
        on_interrupt_accepted: Callable[[str, str, str], None] | None = None,
        publish_interrupt_terminal: Callable[[TurnTerminalStatusWriter, ExecutionAdmission], Awaitable[None]] | None = None,
        input_owner: JobInputOwnerProtocol | None = None,
        dispatch_guard: Callable[[PendingJob, ExecutionQueueRecord], Awaitable[str | None]] | None = None,
        dispatch_waiting_reason: Callable[[ExecutionQueueRecord | ComposerPendingRecord], str | None] | None = None,
        prepare_composer: Callable[[ComposerPendingRecord], Awaitable[JobPreparation | None]] | None = None,
        model_queue_wait: Callable[[ExecutionQueueInput | ComposerQueueInput], Awaitable[QueuedModelWait | None]] | None = None,
    ):
        if (
            isinstance(job_idle_timeout_seconds, bool)
            or job_idle_timeout_seconds <= 0
        ):
            raise ValueError("job_idle_timeout_seconds 必须大于 0")
        if (
            isinstance(job_startup_timeout_seconds, bool)
            or job_startup_timeout_seconds <= 0
        ):
            raise ValueError("job_startup_timeout_seconds 必须大于 0")
        if (
            job_finalization_grace_seconds is not None
            and (
                isinstance(job_finalization_grace_seconds, bool)
                or job_finalization_grace_seconds <= 0
            )
        ):
            raise ValueError("job_finalization_grace_seconds 必须大于 0")
        if (
            isinstance(execution_cancel_timeout_seconds, bool)
            or execution_cancel_timeout_seconds <= 0
        ):
            raise ValueError("execution_cancel_timeout_seconds 必须大于 0")
        self._jobs: dict[str, JobState] = {}
        self._finalization_tasks: set[asyncio.Task[object]] = set()
        self._finalization_errors: dict[str | None, BaseException] = {}
        self._bus: JobEventBusProtocol | None = job_event_bus
        self._thread_current_job: dict[tuple[str, str], str] = {}
        self._pending_queue = JobPendingQueue()
        self._dispatch_lock = asyncio.Lock()
        self._thread_input_admission = ThreadInputAdmission()
        self._recovery = thread_recovery
        self._checked_pauses: set[tuple[str, str]] = set()
        self._preparation_changed = asyncio.Event()
        self._job_creation_locks = KeyLockPool()
        self._pending_restore_locks = KeyLockPool()
        self._pending_refreshes: dict[str, asyncio.Event] = {}
        self._pending_dispatch_locks = KeyLockPool()
        self._preparing_heads: set[tuple[str, str]] = set()
        self._preparations: dict[tuple[str, str | None], int] = {}
        self._closed_scopes: set[tuple[str, str | None]] = set()
        self._admission_state: Literal["open", "draining", "stopping"] = "open"
        self._job_executor = job_executor
        self._session_lifecycle_guard = session_lifecycle_guard
        self._new_execution_guard = new_execution_guard
        self._queue_write_admission: QueueWriteAdmission = queue_write_admission or (
            lambda _session_id, *, thread_id=None: nullcontext()
        )
        self._job_idle_timeout_seconds = job_idle_timeout_seconds
        self._job_idle_timeout_seconds_provider = job_idle_timeout_seconds_provider
        self._job_startup_timeout_seconds = job_startup_timeout_seconds
        self._execution_cancel_timeout_seconds = execution_cancel_timeout_seconds
        # 空闲上限到点时，最后一个模型响应可能已经完成工具阶段、只差落盘/收尾。
        # 默认给一个有界的收尾窗口；生产最多额外 60 秒，避免浏览器工具
        # 刚返回就被空闲上限硬切，同时不会把真正卡住的任务变成无限运行。
        self._configured_job_finalization_grace_seconds = job_finalization_grace_seconds
        self._job_finalization_grace_seconds = (
            job_finalization_grace_seconds
            if job_finalization_grace_seconds is not None
            else min(60.0, max(0.1, job_idle_timeout_seconds * 0.1))
        )
        self._terminal_status_writer = terminal_status_writer
        self._on_interrupt_accepted = on_interrupt_accepted
        self._publish_interrupt_terminal = publish_interrupt_terminal
        self._input_owner = input_owner
        self._dispatch_guard = dispatch_guard
        self._dispatch_waiting_reason = dispatch_waiting_reason
        self._deferred_dispatches: set[tuple[str, str]] = set()
        self._prepare_composer = prepare_composer
        self._model_queue_wait = model_queue_wait
        self._thread_settlements: dict[tuple[str, str], tuple[str, bool, str | None]] = {}
        self._settle_communication_withdrawal: Callable[[str, str, tuple[str, ...]], Awaitable[None]] | None = None
        self._wake_continuations: Callable[[str, str, str], bool] | None = None
        self._publish_thread_settled: Callable[[str, str, str, str | None], None] | None = None
        self._composer_prediction_enabled: Callable[[str], bool] | None = None
        self._publish_thread_idle: Callable[[str, str, str, str], None] | None = None
        self._enter_thread_activity: Callable[[str, str, str], None] | None = None
        self._queue_retry_handles: dict[tuple[str, str], _QueueRetry] = {}
        self._pending_requests = JobPendingRequestService(
            pending_queue=self._pending_queue,
            lock=self._dispatch_lock,
            execution_queue=execution_queue_service,
            get_jobs=lambda: self._jobs,
            get_current_jobs=lambda: self._thread_current_job,
            persist_terminal_status=self._persist_terminal_execution_status,
            input_owner=input_owner,
            guard=new_execution_guard,
        )
        self._control_service = JobControlService(
            get_jobs=lambda: self._jobs,
            get_current_jobs=lambda: self._thread_current_job,
            pending_queue=self._pending_queue,
            pending_requests=self._pending_requests,
            dispatch_lock=self._dispatch_lock,
            schedule_after_resume=self._resume_thread_dispatch,
            schedule_after_cancel=self._finalize_cancelled_job,
            persist_terminal_status=self._persist_terminal_execution_status,
        )

    def _resolve_job_idle_timeout_seconds(self) -> float:
        """返回单个 Job 允许无真实进展的最长间隔。"""
        idle_timeout_seconds = (
            self._job_idle_timeout_seconds_provider()
            if self._job_idle_timeout_seconds_provider is not None
            else self._job_idle_timeout_seconds
        )
        if (
            isinstance(idle_timeout_seconds, bool)
            or not isinstance(idle_timeout_seconds, (int, float))
            or idle_timeout_seconds <= 0
        ):
            raise ValueError("Job idle timeout provider 必须返回大于 0 的数字")
        return float(idle_timeout_seconds)

    def _resolve_finalization_grace_seconds(self, idle_timeout_seconds: float) -> float:
        if self._configured_job_finalization_grace_seconds is not None:
            return self._configured_job_finalization_grace_seconds
        return min(60.0, max(0.1, idle_timeout_seconds * 0.1))

    def assert_accepting_jobs(self) -> None:
        if not self.accepting_jobs:
            raise JobAdmissionClosedError(
                "Workspace API 正在为安全重启排空任务，暂不接受新的 Job"
            )

    def close_admission(self) -> None:
        if self._admission_state == "open":
            self._admission_state = "draining"

    def open_admission(self) -> None:
        if self._admission_state == "stopping":
            raise JobAdmissionClosedError("Workspace API 正在退出，不能重新打开 Job 准入")
        self._admission_state = "open"
        for key, retry_handle in self._queue_retry_handles.items():
            retry_handle.cancel()
            self._schedule_model_queue_retry(key, QueuedModelWait(0))

    async def shutdown(self) -> None:
        """停在当前派发边界，让下一代 Backend 接手未发送的持久队列。"""
        self._admission_state = "stopping"
        for handle in self._queue_retry_handles.values():
            handle.cancel()
        self._queue_retry_handles.clear()
        await self.drain_preparations()
        await self.force_interrupt_active(reason="工作区后端正在关闭", preserve_pending=True)

    async def drain_preparations(
        self, session_ids: list[str] | None = None, *, thread_id: str | None = None,
    ) -> None:
        """准入关闭后排空所选或全部准备；不持调度锁等待或取消原调用。"""
        while True:
            async with self._dispatch_lock:
                if not any(
                    (session_ids is None or sid in session_ids) and (thread_id is None or tid == thread_id)
                    for sid, tid in self._preparations
                ):
                    return
                self._preparation_changed.clear()
            await self._preparation_changed.wait()

    def _spawn_finalization(
        self, coroutine: Coroutine[object, object, object], *, records_errors: bool = False,
    ) -> None:
        task = asyncio.create_task(coroutine)
        self._finalization_tasks.add(task)
        task.add_done_callback(lambda done: self._on_finalization_done(done, records_errors=records_errors))

    def _on_finalization_done(self, task: asyncio.Task[object], *, records_errors: bool) -> None:
        self._finalization_tasks.discard(task)
        try:
            task.result()
        except BaseException as error:
            if not records_errors:
                self._finalization_errors.setdefault(None, error)
            logger.error("Job 后台终态收尾失败", exc_info=error)

    async def drain_finalizations(self) -> None:
        """收完执行根及其 done callback 派生的 writer 和终态事件。"""
        task_jobs = tuple(
            (job, task) for job in self._jobs.values() if (task := job.task) is not None
        )
        if task_jobs:
            # gather 等待已完成任务时也会让其先登记的 done callback 执行，
            # 避免任务体前取消的收尾还没加入集合就误判排空。
            await asyncio.gather(*(task for _, task in task_jobs), return_exceptions=True)
        while self._finalization_tasks:
            await asyncio.gather(
                *tuple(self._finalization_tasks), return_exceptions=True
            )
        errors = self._finalization_errors.copy()
        for job, task in task_jobs:
            if job.task is task and job.status == JobStatus.cancelling and not task.cancelled():
                error = task.exception()
                if error is not None:
                    errors.setdefault(job.job_id, error)
        for job_id in errors:
            if job_id is None:
                continue
            job = self._jobs.get(job_id)
            if job is None or (self._is_terminal_status(job.status) and job.queue_claim is None
                    and self._thread_current_job.get((job.session_id, job.thread_id)) != job_id):
                self._finalization_errors.pop(job_id, None)
        if errors:
            raise BaseExceptionGroup("Job 后台终态收尾失败", list(errors.values()))

    @property
    def accepting_jobs(self) -> bool:
        return self._admission_state == "open"

    @staticmethod
    def reserve_user_execution_identity() -> TurnExecutionIdentity:
        """为普通 Job 一次性分配独立的 Job、Turn 与 admission identity。"""
        return TurnExecutionIdentity(
            job_id=create_prefixed_id("job"),
            turn_id=create_prefixed_id("turn"),
            admission_idempotency_key=create_prefixed_id("adm"),
        )

    @staticmethod
    def reserve_internal_job_id() -> str:
        """为 Turn-less internal Job 预分配可由业务账本持久化的 Job ID。"""
        return create_prefixed_id("job")

    async def drain_blockers(self, *, preserve_paused_queue: bool = False) -> list[JobDrainBlocker]:
        blockers: list[JobDrainBlocker] = []
        async with self._dispatch_lock:
            for job in self._jobs.values():
                if job.internal_reservation or self._is_terminal_status(job.status):
                    continue
                # 已持久化的暂停队列可以留给下一代，活动执行和已有领取仍需排空。
                if (
                    preserve_paused_queue
                    and job.status == JobStatus.queued
                    and job.queue_record is not None and job.queue_record.phase == "queued"
                    and job.queue_record.claim_owner is None
                    and job.queue_claim is None
                    and self.advancement_paused(job.session_id, job.thread_id)
                ):
                    continue
                interrupt_state = SessionInterruptState.get(job.session_id, thread_id=job.thread_id)
                blockers.append(
                    JobDrainBlocker(
                        job_id=job.job_id,
                        session_id=job.session_id,
                        thread_id=job.thread_id,
                        status=job.status,
                        phase=interrupt_state.phase,
                        tool_names=interrupt_state.active_tool_names,
                    )
                )
        return blockers

    async def force_interrupt_active(self, *, reason: str, preserve_pending: bool = False) -> int:
        withdrawn = 0
        if not preserve_pending:
            # 强制排空不能只取消已有 Job，否则首项取消后会派发尚未绑定的用户输入。
            for entry in await self._pending_requests.unpaused_composer_inputs():
                session_id, thread_id = entry.session_id, entry.thread_id
                async with self._queue_write_admission(session_id), self._dispatch_lock:
                    if not self._execution_open(session_id, thread_id) or self.advancement_paused(session_id, thread_id):
                        continue
                    try:
                        await self._pending_requests.execution_queue.withdraw_composer(entry)
                    except QueueOrderConflictError:
                        # 同时封存消费或撤回已先提交；只结算尚未领取的输入。
                        continue
                    self._control_service.notify_changed(session_id, thread_id)
                    withdrawn += 1
        cold_candidates: list[ExecutionQueueRecord] = []
        if self._recovery is not None and not preserve_pending:
            for session_id, thread_id in await self._recovery.pending_keys():
                loaded = await self._pending_requests.execution_queue.load(session_id, thread_id=thread_id)
                cold_candidates.extend(
                    record for record in loaded.records
                    if record.phase == "queued" and record.claim_owner is None
                    and record.cursor.admission.job_id not in self._jobs
                    and not self.advancement_paused(session_id, thread_id)
                )
        blockers = await self.drain_blockers()
        if not blockers and not cold_candidates:
            return withdrawn
        if self._bus is None:
            raise RuntimeError("JobService 未绑定 JobEventBus")

        active_blockers: list[JobDrainBlocker] = []
        sessions_with_pending_jobs: set[str] = set()
        unstarted_blocker_ids: set[str] = set()
        cold_cancelled = 0
        tasks: list[asyncio.Task] = []
        now = datetime.now()  # noqa: DTZ005
        async with self._dispatch_lock:
            for blocker in blockers:
                job = self._jobs.get(blocker.job_id)
                if job is None or self._is_terminal_status(job.status):
                    continue
                paused = self.advancement_paused(job.session_id, job.thread_id)
                if job.status in {JobStatus.accepted, JobStatus.queued} and (
                    paused or (preserve_pending and job.queue_record is not None)
                ):
                    continue
                if preserve_pending and job.queue_claim is not None and self._pending_dispatch_unstarted(job):
                    await job.close_claim()
                    self._thread_current_job.pop((job.session_id, job.thread_id))
                    self._jobs.pop(job.job_id)
                    continue
                if paused:
                    # 运行时关闭不等于用户放弃暂停任务；仍结算协程，保留后续执行依据。
                    job.preserve_pause_on_exit = True
                active_blockers.append(blocker)
                job.cancellation_reason = reason
                if job.status in {JobStatus.accepted, JobStatus.queued}:
                    was_queued = job.status == JobStatus.queued
                    await self._persist_terminal_execution_status(job, "cancelled")
                    transition_job_status(
                        job,
                        JobStatus.cancelled,
                        error_message=reason,
                        now=now,
                    )
                    sessions_with_pending_jobs.add(job.session_id)
                    unstarted_blocker_ids.add(job.job_id)
                    if was_queued:
                        self._pending_queue.remove(job.session_id, job.job_id)
                    # 每项成功后立即完成事件；后续项失败不得漏掉此前取消。
                    await self._bus.publish(
                        job_id=job.job_id, event_type=EventType.JOB_CANCELLED,
                        payload={"session_id": job.session_id}, agent_id="job_service",
                    )
                    continue
                transition_job_status(job, JobStatus.cancelling, now=now)
                if job.task is not None and not job.task.done():
                    tasks.append(job.task)

        if not active_blockers and not cold_candidates:
            return withdrawn
        for blocker in active_blockers:
            if blocker.job_id in unstarted_blocker_ids:
                continue
            await self._bus.publish(
                job_id=blocker.job_id,
                event_type=EventType.SESSION_INTERRUPTED,
                payload={
                    "session_id": blocker.session_id,
                    "phase": blocker.phase or "runtime_restart",
                    "tool_name": ", ".join(blocker.tool_names) or None,
                    "interrupted_at": datetime.now().astimezone().isoformat(),
                },
                agent_id="runtime_service",
            )

        for task in tasks:
            task.cancel()
        failed_tasks: set[asyncio.Task] = set()
        errors: list[BaseException] = []
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for task, result in zip(tasks, results, strict=True):
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    failed_tasks.add(task)
                    errors.append(result)
        for blocker in active_blockers:
            job = self._jobs.get(blocker.job_id)
            if job is None or job.status != JobStatus.cancelling or job.task in failed_tasks:
                continue
            try:
                await self._finalize_cancelled_job(job)
            except Exception as error:  # noqa: BLE001
                # 一项落盘失败不阻止其它 thread 收尾；失败项保留原槽供重试。
                errors.append(error)
        for record in cold_candidates:
            admission = record.cursor.admission
            if admission.job_id in self._jobs:
                continue
            try:
                current = await self._pending_requests.execution_queue.record(
                    admission.session_id, admission.thread_id, admission.job_id,
                )
                if current.phase != "queued" or current.claim_owner is not None:
                    continue
                if not await self._persist_terminal_execution_status(admission, "cancelled"):
                    raise RuntimeError(f"已接受 Job 缺少 canonical terminal owner: job_id={admission.job_id}")
                self._control_service.notify_changed(admission.session_id, admission.thread_id)
                await self._bus.publish(
                    job_id=admission.job_id, event_type=EventType.JOB_CANCELLED,
                    payload={"session_id": admission.session_id}, agent_id="job_service",
                )
                sessions_with_pending_jobs.add(admission.session_id)
                cold_cancelled += 1
            except Exception as error:  # noqa: BLE001
                # 已登记但尚未投影成 Job 的队列候选也逐项结算；失败项留给原恢复索引重试。
                errors.append(error)
        for session_id in sessions_with_pending_jobs:
            try:
                await self._pending_requests.refresh_version(session_id)
            except Exception as error:  # noqa: BLE001
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("批量取消 Job 收尾失败", errors)
        return withdrawn + len(active_blockers) + cold_cancelled

    async def list(self, session_id: str | None = None) -> list[JobDTO]:
        if session_id is not None:
            async def restore_and_list() -> list[JobDTO]:
                await self._refresh_pending(session_id)
                return self._list_loaded_jobs(session_id)

            return await self.run_session_preparation(
                session_id,
                restore_and_list,
            )
        return self._list_loaded_jobs(None)

    def _list_loaded_jobs(self, session_id: str | None) -> list[JobDTO]:
        jobs = []
        for job in self._jobs.values():
            if job.internal_reservation:
                continue
            if session_id is None or job.session_id == session_id:
                jobs.append(JobDTO(
                    job_id=job.job_id,
                    message_id=job.message_id,
                    session_id=job.session_id,
                    thread_id=job.thread_id,
                    mode=RunMode.single_agent,
                    status=job.status,
                    entry_agent=job.agent_id,
                    progress=job.progress,
                    current_step=job.current_step,
                    error_message=job.error_message,
                    metadata={},
                    created_at=job.created_at,
                    updated_at=job.updated_at,
                    ended_at=job.ended_at
                ))
        return jobs

    async def get(self, job_id: str) -> JobDTO:
        job = self._jobs.get(job_id)
        if not job:
            raise ValueError(f"Job {job_id} not found")

        return JobDTO(
            job_id=job.job_id,
            message_id=job.message_id,
            session_id=job.session_id,
            thread_id=job.thread_id,
            mode=RunMode.single_agent,
            status=job.status,
            entry_agent=job.agent_id,
            progress=job.progress,
            current_step=job.current_step,
            error_message=job.error_message,
            metadata={},
            created_at=job.created_at,
            updated_at=job.updated_at,
            ended_at=job.ended_at
        )

    def active_execution_input(self, admission: ExecutionAdmission, gateway_id: str) -> str | tuple[str, str] | None:
        """核实运行中的原执行。返回原用户输入或任务运行身份，不采用上轮输入。"""
        if (self.active_thread_execution_admission(admission.session_id, admission.thread_id) != admission
                or self.execution_control_blocker(admission.job_id)):
            raise PermissionError("原执行已取消、暂停或被替换")
        job = self._jobs[admission.job_id]
        if job.gateway_id != gateway_id:
            raise PermissionError("当前入口与执行所属 Gateway 不匹配")
        if not job.restoring_execution and job.queue_record:
            if job.queue_record.composer_source == "user":
                return job.message
            if job.queue_record.composer_source == "persistent_task":
                task_id = job.message_metadata["task_id"]
                run_id = job.message_metadata["task_run_id"]
                if not isinstance(task_id, str) or not isinstance(run_id, str):
                    raise RuntimeError("持久任务执行缺少原运行身份")
                return task_id, run_id
        return None

    def is_persistent_task_root(self, job_id: str) -> bool:
        """开轮来源由原领取记录冻结。后续轮内追加不会改变该执行的用量归属。"""
        record = self._jobs[job_id].queue_record
        if record is None:
            raise RuntimeError(f"已启动 Job 缺少队列领取记录: {job_id}")
        return record.composer_source == "persistent_task"

    def active_thread_execution_admission(self, session_id: str, thread_id: str) -> ExecutionAdmission | None:
        """读取精确 Thread 当前可接收控制的活动执行准入。"""
        job_id = self._thread_current_job.get((session_id, thread_id))
        if job_id is None:
            return None
        job = self._jobs[job_id]
        if job.internal_reservation or job.status not in PAUSABLE_JOB_STATUSES:
            return None
        record = job.queue_record
        if record is None or record.input.execution_binding != job.execution_binding:
            raise RuntimeError(f"活动 Job 与原准入绑定不一致: {job_id}")
        return record.cursor.admission

    def execution_control_blocker(self, job_id: str) -> str | None:
        """只查看原驻留 Job；不恢复队列，不扫描所有执行。"""
        job = self._jobs.get(job_id)
        if job is None:
            return "execution_not_resident"
        if job.status == JobStatus.cancelling or job.user_interrupt.request_id is not None:
            return "interrupt_in_progress"
        return None if job.status == JobStatus.running else "execution_not_running"

    async def bind_thread_interrupt(
        self, session_id: str, thread_id: str, operation_id: str, *, policy: SessionStopPolicy,
    ) -> ThreadInterruptBinding:
        async with self._queue_write_admission(session_id), self._dispatch_lock:
            current = self.active_thread_execution_admission(session_id, thread_id)
            return await self._pending_requests.execution_queue.bind_thread_interrupt(
                session_id, thread_id, operation_id=operation_id,
                binding=ThreadInterruptBinding(execution_id=None if current is None else current.execution_id, policy=policy),
            )

    def resident_interrupt_id(self, job_id: str) -> str | None:
        job = self._jobs.get(job_id)
        return None if job is None else job.user_interrupt.request_id

    def accept_user_interrupt(self, admission: ExecutionAdmission, request_id: str) -> JobInterrupt:
        # 持久接受后同步登记，scope 在释放控制权之前就能看到原 Job 的请求。
        active_job_id = self._thread_current_job.get((admission.session_id, admission.thread_id))
        job = self._jobs[admission.job_id]
        if (active_job_id != job.job_id or job.queue_record is None
                or job.queue_record.cursor.admission != admission
                or self._is_terminal_status(job.status)):
            raise ValueError("用户中断的目标执行已不再活动")
        if job.user_interrupt.request_id is not None:
            if job.user_interrupt.request_id != request_id:
                raise ValueError("原 Job 已接受另一条打断请求")
            return job.user_interrupt
        job.user_interrupt.request_id = request_id
        if self._on_interrupt_accepted is not None:
            try:
                self._on_interrupt_accepted(admission.session_id, admission.thread_id, admission.execution_id)
            except Exception as error:  # noqa: BLE001 — 插件观察失败不能撤回已提交的控制决定。
                report_failure(error, detail=f"打断已受理，插件观察通知失败: request_id={request_id}")
        return job.user_interrupt

    async def permits_idle_input(self, session_id: str, thread_id: str) -> bool:
        """调用方持有 Thread 准入直至提交，其他来源及暂停共用这道门。"""
        if not self._thread_input_admission.held_by_current_task(session_id, thread_id):
            raise RuntimeError("空闲输入检查必须持有原 Thread 准入")
        if not self._execution_open(session_id, thread_id) or (session_id, thread_id) in self._thread_current_job:
            return False
        if await self._pending_requests.execution_queue.blocks_idle(session_id, thread_id):
            return False
        return self._execution_open(session_id, thread_id) and (session_id, thread_id) not in self._thread_current_job

    async def run_thread_idle_operation(
        self,
        session_id: str,
        thread_id: str,
        operation: Callable[[], Awaitable[T]],
    ) -> T:
        """准入覆盖空闲检查和修改；不跨业务 await 持有全局调度锁。"""
        async with self.thread_input_admission(session_id, thread_id):
            loaded = await self._refresh_pending(session_id, thread_id)
            active_job_id = self._thread_current_job.get((session_id, thread_id))
            blocking_job_id = active_job_id or next((
                job.job_id for job in self._jobs.values()
                if job.session_id == session_id and job.thread_id == thread_id and job.status not in TERMINAL_JOB_STATUSES
            ), None)
            if blocking_job_id is not None:
                raise ThreadNotIdleError(
                    "线程存在运行中或正在收尾的任务，不能修改 checkpoint: "
                    f"session_id={session_id}, thread_id={thread_id}, blocking_job_id={blocking_job_id}"
                )
            pending_input = next((
                entry for entry in loaded.entries
                if isinstance(entry, ComposerPendingRecord) and entry.thread_id == thread_id
            ), None)
            if pending_input is not None:
                raise ThreadNotIdleError(
                    "线程存在已接收的排队输入，不能修改 checkpoint: "
                    f"session_id={session_id}, thread_id={thread_id}, operation_id={pending_input.operation_id}"
                )
            return await operation()

    async def run_session_preparation(
        self,
        session_id: str,
        operation: Callable[[], Awaitable[T]],
        *,
        thread_id: str | None = None,
        require_open_admission: bool = True,
    ) -> T:
        """登记会话存储窗口；外部新准入检查 admission，既有工作恢复可显式跳过。"""
        async with self._session_preparation(
            session_id, thread_id=thread_id, require_open_admission=require_open_admission,
        ):
            return await operation()

    @asynccontextmanager
    async def thread_input_admission(
        self, session_id: str, thread_id: str, *, require_open_admission: bool = True,
    ) -> AsyncIterator[None]:
        # 等锁者也计入排空；只有同一个 Task 可以重入。
        if self._thread_input_admission.held_by_current_task(session_id, thread_id):
            yield
            return
        if self._recovery is not None:
            await self._recovery.ensure_ready(session_id, thread_id)
        async with (
            self._session_preparation(session_id, thread_id=thread_id, require_open_admission=require_open_admission),
            self._thread_input_admission.hold(session_id, thread_id),
        ):
            await self._load_pause(session_id, thread_id)
            with self._recovery.writing(session_id, thread_id) if self._recovery is not None else nullcontext():
                yield

    async def _load_pause(self, session_id: str, thread_id: str) -> None:
        # 空队列也能暂停。首次准入与控制提交串行，恢复旧快照不能覆盖新控制。
        key = session_id, thread_id
        if self._recovery is None or key in self._checked_pauses:
            return
        pause = await self._pending_requests.execution_queue.pause_state(*key)
        if pause is not None:
            self.restore_paused_threads((pause,))
        self._checked_pauses.add(key)

    @asynccontextmanager
    async def _session_preparation(
        self, session_id: str, *, thread_id: str | None = None, require_open_admission: bool = True,
    ) -> AsyncIterator[None]:
        async with self._dispatch_lock:
            if require_open_admission:
                self.assert_accepting_jobs()
            self._session_lifecycle_guard(session_id)
            if self._control_closed(session_id, thread_id):
                if self._new_execution_guard is not None:
                    self._new_execution_guard(session_id, thread_id)
                raise SessionDeletionPendingError(
                    f"session_deletion_pending: 会话正在删除，拒绝写入新消息: {session_id}"
                )
            scope = (session_id, thread_id)
            self._preparations[scope] = self._preparations.get(scope, 0) + 1
        try:
            yield
        finally:
            # 计数与事件只在本事件循环同步更新；归还不能在锁等待中被再次取消。
            remaining = self._preparations[scope] - 1
            if remaining:
                self._preparations[scope] = remaining
            else:
                self._preparations.pop(scope, None)
            self._preparation_changed.set()

    def has_session_preparation(self, session_id: str) -> bool:
        return any(sid == session_id for sid, _ in self._preparations)

    def _control_closed(self, session_id: str, thread_id: str | None = None) -> bool:
        return (session_id, None) in self._closed_scopes or (session_id, thread_id) in self._closed_scopes

    def _execution_open(self, session_id: str, thread_id: str) -> bool:
        if self._admission_state == "stopping" or self._control_closed(session_id, thread_id):
            return False
        if self._new_execution_guard is not None:
            try:
                self._new_execution_guard(session_id, thread_id)
            except (SessionArchiveConflictError, SessionDeletionPendingError):
                return False
        return True

    def assert_session_control_open(self, session_id: str, thread_id: str | None = None) -> None:
        """同一事件循环内，调用方核对后同步提交，或进入受停止排空保护的准备。"""
        if self._control_closed(session_id, thread_id):
            raise SessionDeletionPendingError(f"会话停止或删除中，拒绝新业务操作: {session_id}")

    async def run_session_control_operation(
        self,
        session_id: str,
        operation: Callable[[], Awaitable[T]],
        *,
        deadline: float | None,
        thread_id: str | None = None,
    ) -> T:
        return await self._run_control_scopes(
            [session_id], operation, deadline=deadline, thread_id=thread_id,
        )

    async def run_sessions_control_operation(
        self,
        session_ids: list[str],
        operation: Callable[[], Awaitable[T]],
        *,
        deadline: float,
    ) -> T:
        return await self._run_control_scopes(session_ids, operation, deadline=deadline, thread_id=None)

    async def _run_control_scopes(
        self, session_ids: list[str], operation: Callable[[], Awaitable[T]], *,
        deadline: float | None, thread_id: str | None,
    ) -> T:
        """停止与删除共用的准入关闭；旧执行收尾期间禁止队列启动后继。"""
        normalized_session_ids = sorted(set(session_ids))
        failure_detail = (
            "Session 删除准入等待已达总截止时间；原准备窗口仍保留: "
            f"session_ids={','.join(normalized_session_ids)}, "
        )
        if deadline is not None and deadline <= asyncio.get_running_loop().time():
            raise SubtreeDeleteWaitTimeout(failure_detail + "phase=job-dispatch")
        if not normalized_session_ids:
            return await operation()
        budget = asyncio.timeout_at(deadline)
        admitted: set[tuple[str, str | None]] = set()
        phase = "job-dispatch"
        try:
            async with budget:
                while True:
                    async with self._dispatch_lock:
                        conflicts = any(
                            sid in normalized_session_ids and (thread_id is None or tid in (None, thread_id))
                            for sid, tid in self._closed_scopes
                        )
                        if not conflicts:
                            admitted = {(sid, thread_id) for sid in normalized_session_ids}
                            self._closed_scopes.update(admitted)
                            break
                        if deadline is not None:
                            raise RuntimeError(f"会话停止已在进行: {normalized_session_ids}")
                        self._preparation_changed.clear()
                    await self._preparation_changed.wait()
                phase = "job-preparation"
                await self.drain_preparations(normalized_session_ids, thread_id=thread_id)
            # 准备与物理删除串行使用同一绝对截止，不叠加或重置计时器。
            return await operation()
        except TimeoutError as error:
            if budget.expired():
                raise SubtreeDeleteWaitTimeout(failure_detail + f"phase={phase}") from error
            raise
        finally:
            if admitted:
                # 仅归还本次临时准入；删除后的长期拒绝由权威 catalog 负责。
                self._closed_scopes.difference_update(admitted)
                self._preparation_changed.set()

    async def list_steps(self, job_id: str) -> list[StepDTO]:
        job = self._jobs.get(job_id)
        if not job:
            raise ValueError(f"Job {job_id} not found")
        return job.steps

    async def control(
        self,
        job_id: str,
        control_request: JobControlRequest,
        *, interrupt_request_id: str | None = None,
    ) -> JobControlResponseDTO:
        job = self._jobs.get(job_id)
        # 已接受的中断继续按原执行身份结算。外部 Job 控制参与目录写准入。
        admission = (self._execution_write_admission(job.session_id, job.thread_id)
                     if job is not None and interrupt_request_id is None else None)
        result = await self._control_service.control(
            job_id, control_request, interrupt_request_id=interrupt_request_id, admission=admission,
        )
        if result.status == JobStatus.cancelled and (result.session_id, result.thread_id) in self._queue_retry_handles:
            await self._dispatch_next_queued_execution(result.session_id, thread_id=result.thread_id)
        return result

    async def cancel_task_job(self, session_id: str, job_id: str) -> None:
        if job_id not in self._jobs:
            await self._refresh_pending(session_id)
        await self._control_service.control(job_id, JobControlRequest(action=ControlAction.cancel))

    async def settle_task_job_cancellation(self, job_id: str) -> None:
        await self.settle_jobs([job_id])
        job = self._jobs[job_id]
        if job.status == JobStatus.cancelling:
            await self._finalize_cancelled_job(job)

    async def release_task_execution_pause(self, session_id: str, thread_id: str, execution_id: str) -> None:
        async with self._dispatch_lock:
            pause = await self._pending_requests.execution_queue.pause_state(session_id, thread_id)
            if pause is None or pause.execution_id != execution_id:
                return
            await self._control_service.clear_advancement(session_id, thread_id)
        await self._resume_thread_dispatch(session_id, thread_id)

    def advancement_paused(self, session_id: str, thread_id: str) -> bool:
        return self._control_service.advancement_paused(session_id, thread_id)

    async def dispatch_composer_input(self, session_id: str, thread_id: str) -> ComposerQueueReceipt | None:
        # 正常领取已经在启动提交后发布队列。等待另一派发者时先展示待发项，
        # 未领取、取消或失败时仍须公布已提交的输入。
        if self._pending_dispatch_locks.lock_for(f"{session_id}/{thread_id}").locked():
            self._control_service.notify_changed(session_id, thread_id)
        if self._recovery is not None:
            await self._recovery.ensure_ready(session_id, thread_id)
            async with self._thread_input_admission.hold(session_id, thread_id):
                await self._load_pause(session_id, thread_id)
        started = None
        try:
            started = await self._dispatch_next_queued_execution(session_id, thread_id=thread_id)
            return started.receipt if started else None
        finally:
            if not started:
                self._control_service.notify_changed(session_id, thread_id)

    def notify_execution_input_changed(self, session_id: str, thread_id: str) -> None:
        self._control_service.notify_from_writer(session_id, thread_id)

    async def thread_control_snapshot(self, session_id: str, thread_id: str) -> ThreadExecutionControlDTO:
        if self._recovery is not None:
            await self._recovery.ensure_ready(session_id, thread_id, observe=True)
        async with self._thread_input_admission.hold(session_id, thread_id):
            await self._load_pause(session_id, thread_id)
            return await self._control_service.snapshot(session_id, thread_id)

    def running_thread_jobs(self) -> tuple[tuple[str, str, str], ...]:
        """只读取当前运行槽，用于工作区活动观察的冷启动。"""
        return tuple((session_id, thread_id, job_id)
                     for (session_id, thread_id), job_id in self._thread_current_job.items()
                     if not self._is_terminal_status(self._jobs[job_id].status))

    async def stream_thread_control(
        self, session_id: str, thread_id: str, *,
        admit: Callable[[], AbstractAsyncContextManager[None]],
    ) -> AsyncIterator[ThreadControlFrame]:
        if self._recovery is not None:
            await self._recovery.ensure_ready(session_id, thread_id, observe=True)
            async with self._thread_input_admission.hold(session_id, thread_id):
                await self._load_pause(session_id, thread_id)
        async with aclosing(self._control_service.changes(session_id, thread_id, admit=admit)) as frames:
            async for frame in frames:
                yield frame

    @asynccontextmanager
    async def _execution_write_admission(self, session_id: str, thread_id: str) -> AsyncIterator[None]:
        # 推进门的提交与 Goal 空闲准入互斥，继续的跨进程准备仍在锁外。
        if self._recovery is not None:
            await self._recovery.ensure_ready(session_id, thread_id)
        async with self._thread_input_admission.hold(session_id, thread_id), self._queue_write_admission(session_id):
            await self._load_pause(session_id, thread_id)
            if self._new_execution_guard is not None:
                self._new_execution_guard(session_id, thread_id)
            yield

    async def control_thread_advancement(
        self, session_id: str, thread_id: str, *, action: str,
        expected_execution_id: str | None = None, expected_pause_id: str | None = None,
        operation_id: str | None = None,
        resume_execution: Callable[[ExecutionQueuePause], Awaitable[str]] | None = None,
    ) -> ThreadExecutionControlDTO:
        if action not in {"pause", "resume"}:
            raise ValueError(f"不是推进控制动作: {action}")

        # 原暂停门校验与丢失执行的续跑登记仍串行。后续模型准备不能阻塞新的输入或暂停。
        async with self.thread_input_admission(session_id, thread_id):
            paused = await self._control_service.change_advancement(
                session_id, thread_id, action=action, expected_execution_id=expected_execution_id,
                expected_pause_id=expected_pause_id, operation_id=operation_id,
                admit=lambda: self._execution_write_admission(session_id, thread_id), resume_execution=resume_execution,
            )
        if paused is not None:
            return paused
        await self._resume_thread_dispatch(session_id, thread_id)
        return await self._control_service.snapshot(session_id, thread_id)

    def restore_paused_threads(self, pauses: tuple[ExecutionQueuePause, ...]) -> None:
        self._control_service.restore_pauses(pauses)
        self._checked_pauses.update((pause.session_id, pause.thread_id) for pause in pauses)

    async def _resume_thread_dispatch(self, session_id: str, thread_id: str) -> None:
        # 原准备尚未返回时，已提交的继续必须重新准备，不能被旧结果再次暂停。
        self._preparing_heads.discard((session_id, thread_id))
        await self._refresh_pending(session_id, thread_id)
        await self._dispatch_next_queued_execution(session_id, thread_id=thread_id)

    async def resume_deferred_dispatches(self) -> None:
        for session_id, thread_id in tuple(self._deferred_dispatches):
            await self._dispatch_next_queued_execution(session_id, thread_id=thread_id)

    async def list_pending(
        self, session_id: str, *, thread_id: str | None = None,
        after_commit: int | None = None, expected_revision: int | None = None,
    ) -> PendingRequestListDTO:
        return await self._pending_requests.list(
            session_id, thread_id=thread_id, after_commit=after_commit, expected_revision=expected_revision,
        )

    async def list_pending_summaries(
        self,
        session_id: str,
        *,
        limit: int,
        thread_id: str,
    ) -> PendingRequestSummaryListDTO:
        """调用方的 Session 读准入覆盖摘要；只读查询不再次申请新业务准入。"""
        return await self._pending_requests.list_summaries(
            session_id, limit=limit, thread_id=thread_id,
        )

    async def withdraw_collaboration_job(
        self, record: ExecutionQueueRecord, *, reason: str = "withdrawn",
        message: str | None = None, authorize: Callable[[], None] | None = None,
    ) -> bool:
        """与原 FIFO 领取锁竞争；不依赖前端队列镜像，也不取消已领取执行。"""
        admission = record.cursor.admission
        session_id, thread_id, job_id = admission.session_id, admission.thread_id, admission.job_id
        async with self._queue_write_admission(session_id), self._dispatch_lock:
            durable, _version = await self._pending_requests.execution_queue.dispatch(session_id, thread_id, job_id)
            if durable.outcome == "cancelled" and durable.phase == "terminal":
                # 原撤回若已提交终态但尚未更新 inbox，按同一队列事实对账。
                terminal = await run_sync_shielded(self._terminal_status_writer.execution_terminal_result, admission)
                return terminal is not None and terminal.failure is not None and terminal.failure.get("code") == reason
            if durable.phase != "queued":
                return False
            if authorize is not None:
                authorize()
            writer = self._terminal_status_writer
            if writer is None:
                raise RuntimeError("撤回通信缺少原执行终态 owner")
            applied = await run_sync_shielded(
                writer.mark_job_terminal_status, session_id=session_id, thread_id=thread_id, job_id=job_id,
                status="cancelled", failure={"code": reason, "message": message or "协作输入在领取前结束"},
            )
            if not applied:
                raise RuntimeError(f"撤回队列项未得到持久终态: {job_id}")
            if job_id in self._pending_queue.queued_job_ids(session_id, thread_id):
                self._pending_queue.remove(session_id, job_id)
            job = self._jobs.get(job_id)
            if job is not None and not self._is_terminal_status(job.status):
                transition_job_status(job, JobStatus.cancelled, error_message=message or "原发送 Thread 已撤回协作消息")
            self._control_service.notify_changed(session_id, thread_id)
        await self._dispatch_next_queued_execution(session_id, thread_id=thread_id)
        return True

    async def remove_pending(
        self,
        session_id: str,
        message_id: str,
    ) -> PendingRequestListDTO:
        async def remove_prepared() -> PendingRequestListDTO:
            loaded = await self._refresh_pending(session_id)
            async with self._queue_write_admission(session_id):
                target = await self._pending_requests.remove(session_id, message_id)
            await self._dispatch_loaded_pending(session_id, loaded, thread_id=target)
            snapshot = await self._pending_requests.list(session_id, thread_id=target)
            await self._publish_pending(snapshot, "pending_request_removed")
            return snapshot

        return await self.run_session_preparation(session_id, remove_prepared)

    async def withdraw_pending(
        self, session_id: str, thread_id: str, *, message_ids: tuple[str, ...], for_edit: bool = False,
    ) -> PendingRequestWithdrawalDTO:
        async def withdraw_prepared() -> PendingRequestWithdrawalDTO:
            loaded = await self._refresh_pending(session_id, thread_id)
            async with self._queue_write_admission(session_id, thread_id=thread_id):
                withdrawal = await self._pending_requests.withdraw(session_id, thread_id, message_ids, for_edit=for_edit)
            if withdrawal.communication_admissions and self._settle_communication_withdrawal is not None:
                await self._settle_communication_withdrawal(session_id, thread_id, withdrawal.communication_admissions)
            outcomes = withdrawal.outcomes
            await self._dispatch_loaded_pending(session_id, loaded, thread_id=thread_id)
            withdrawn = next((message_id for message_id, outcome in outcomes.items() if outcome == "withdrawn"), None)
            if withdrawn is not None and self._wake_continuations is not None:
                self._wake_continuations(session_id, thread_id, f"withdraw:{withdrawn}")
            snapshot = await self._pending_requests.list(session_id, thread_id=thread_id)
            await self._publish_pending(snapshot, "pending_requests_withdrawn")
            return PendingRequestWithdrawalDTO(snapshot=snapshot, outcomes=outcomes)

        async def withdraw_and_converge() -> PendingRequestWithdrawalDTO:
            operation = asyncio.create_task(withdraw_prepared())
            try:
                return await asyncio.shield(operation)
            except asyncio.CancelledError:
                async def settle() -> None:
                    await operation

                await run_cleanup_shielded(settle)
                raise

        return await self.run_session_preparation(session_id, withdraw_and_converge, thread_id=thread_id)

    async def reorder_pending(self, session_id: str, thread_id: str, *, message_ids: tuple[str, ...],
                              expected_thread_revision: int) -> PendingRequestListDTO:
        async def reorder_and_publish() -> PendingRequestListDTO:
            # 调序与最终领取串行，不排在可能跨网络的队首准备之后。
            async with self._queue_write_admission(session_id, thread_id=thread_id), self._dispatch_lock:
                if self._new_execution_guard is not None:
                    self._new_execution_guard(session_id, thread_id)
                ordered = await self._pending_requests.execution_queue.reorder(session_id, thread_id,
                    message_ids=message_ids, expected_revision=expected_thread_revision)
                self._pending_queue.reorder(session_id, thread_id, tuple(
                    record.cursor.admission.job_id for record in ordered.records if record.phase == "queued"
                ))
                if ordered.revision != expected_thread_revision:
                    refreshing = self._pending_refreshes.get(session_id)
                    if refreshing is not None:
                        refreshing.set()
            if (session_id, thread_id) not in self._preparing_heads:
                await self._dispatch_next_queued_execution(session_id, thread_id=thread_id)
            snapshot = await self._pending_requests.list(session_id, thread_id=thread_id)
            await self._publish_pending(snapshot, "pending_order_updated")
            return snapshot

        async def reorder_prepared() -> PendingRequestListDTO:
            operation = asyncio.create_task(reorder_and_publish())
            try:
                return await asyncio.shield(operation)
            except asyncio.CancelledError:
                async def settle_reorder() -> None:
                    await operation

                await run_cleanup_shielded(settle_reorder)
                raise

        return await self.run_session_preparation(session_id, reorder_prepared, thread_id=thread_id)

    def _remove_session_slots(self, session_id: str) -> None:
        for key in tuple(self._thread_current_job):
            if key[0] == session_id:
                self._thread_current_job.pop(key)

    async def stop_session_jobs(
        self, session_id: str, *, thread_id: str | None = None,
        delete_records: bool = True, discard_pending: bool = True,
        pause_pending: bool = False, thread_deletion: bool = False,
    ) -> int:
        """准入关闭后结算目标执行；停止、队列丢弃和删除内存记录独立选择。"""
        if thread_deletion and (thread_id is None or not discard_pending or not delete_records):
            raise ValueError("Thread 删除必须结算精确目标的全部 Job 和待处理输入")
        composer = ()
        if not thread_deletion:
            loaded = await self._pending_requests.load(session_id)
            await self._load_pending_records(session_id, loaded, deleting=True)
            composer = tuple(entry for entry in loaded.entries if isinstance(entry, ComposerPendingRecord)
                             and (thread_id is None or entry.thread_id == thread_id))
        async with self._dispatch_lock:
            if discard_pending:
                for entry in composer:
                    await self._pending_requests.execution_queue.withdraw_composer(entry)
            # keep 仅保留用户排队输入，旧的内部工作须结算，不能在再次继续时复活。
            jobs = [job for job in self._jobs.values() if job.session_id == session_id
                    and (thread_id is None or job.thread_id == thread_id)
                    and (discard_pending
                         or pause_pending and not (job.queue_record and job.queue_record.reorderable)
                         or job.status not in {JobStatus.accepted, JobStatus.queued})]
            # 排队项逐条提交并移除镜像；全部成功后才取消活任务。
            # 后续落盘失败不能把仍运行的任务留在 cancelling。
            for job in jobs:
                if job.status in {JobStatus.accepted, JobStatus.queued}:
                    was_queued = job.status == JobStatus.queued
                    await self._persist_terminal_execution_status(job, "cancelled")
                    job.cancellation_reason = "会话停止时清理任务"
                    transition_job_status(job, JobStatus.cancelled, error_message=job.cancellation_reason)
                    if was_queued:
                        self._pending_queue.remove(session_id, job.job_id)
            for job in jobs:
                if not self._is_terminal_status(job.status):
                    job.cancellation_reason = "会话停止时清理任务"
                    transition_job_status(job, JobStatus.cancelling)
            tasks = [job.task for job in jobs if job.task is not None and not job.task.done()]
        for task in tasks:
            task.cancel()
        await self.settle_jobs([job.job_id for job in jobs])
        for job in jobs:
            if job.status == JobStatus.cancelling:
                await self._finalize_cancelled_job(job)
            elif job.queue_claim is not None:
                await job.close_claim()
        if thread_deletion:
            assert thread_id is not None
            # 冷记录直到物理回收前仍存在，普通目录读不到；直接结算，无需装载正文或替换兄弟队列。
            queue = self._pending_requests.execution_queue
            async with queue.deleting_thread_entries(session_id, thread_id) as entries:
                for entry in entries:
                    if isinstance(entry, ComposerPendingRecord):
                        await queue.withdraw_composer(entry)
                    elif not await self._persist_terminal_execution_status(entry.cursor.admission, "cancelled"):
                        raise RuntimeError(f"Thread 删除缺少 Job 终态写入 owner: {entry.cursor.admission.job_id}")
        async with self._dispatch_lock:
            if thread_deletion:
                assert thread_id is not None
                self._control_service.retire_deleted_thread(session_id, thread_id)
            elif pause_pending and not discard_pending:
                targets = {self._jobs[job_id].thread_id for job_id in self._pending_queue.queued_job_ids(session_id, thread_id)}
                targets.update(entry.thread_id for entry in composer)
                targets.update(self._control_service.paused_threads(session_id, thread_id))
                for target in targets:
                    await self._control_service.pause_pending_thread(session_id, target)
            else:
                await self._control_service.clear_advancement(session_id, thread_id)
            if pause_pending or discard_pending:
                self._cancel_queue_retries(session_id, thread_id)
                self._pending_requests.clear_head_wait(session_id, thread_id)
            for job in jobs:
                if delete_records:
                    self._jobs.pop(job.job_id, None)
                slot = (session_id, job.thread_id)
                if self._thread_current_job.get(slot) == job.job_id:
                    self._thread_current_job.pop(slot)
            if discard_pending and thread_id is None:
                self._remove_session_slots(session_id)
                self._pending_queue.clear(session_id)
        if not (delete_records and thread_id is None):
            await self._pending_requests.refresh_version(session_id)
        return len(jobs)

    async def settle_jobs(self, job_ids: list[str]) -> None:
        """包装任务的有界取消不代表执行器退出；排空须等到真实执行根结束。"""
        tasks = {task for job_id in job_ids for task in (
            self._jobs[job_id].task, self._jobs[job_id].execution_task,
        ) if task is not None}
        # 等待者超时只结束等待。原 Job 持有执行权，继续完成取消和落盘。
        results = await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
        errors = [result for result in results
                  if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError)]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("停止 Job 收尾失败", errors)

    async def start_job(
        self,
        session_id: str,
        message: str,
        *,
        thread_id: str,
        execution_binding: ExecutionBinding | None = None,
        reserved_job_id: str | None = None,
        agent_id: str = "default",
        message_id: str,
        attachments: list[AttachmentRef] | None = None,
        message_created_at: str,
        message_metadata: dict[str, object] | None = None,
        queue_dispatch_policy: QueueDispatchPolicy = "after_execution",
    ) -> JobDispatchSnapshotDTO:
        if reserved_job_id is not None and (
            not isinstance(reserved_job_id, str) or not reserved_job_id.strip()
        ):
            raise ValueError("预留 Job ID 必须是非空字符串")

        # TODO: 定位并精简真实消息派发中的必要等待；2026-11-24 隔离 Gateway/Workbench
        # 暖失败样本的 start_job 为 394–654ms，完整点击至错误 DOM p95 为 1283.8ms。
        # 原件目录：out/tests/temp/2026/11/24/capability_latency/artifacts/，
        # run-4/capability-invalid-result.json 与 run-5/backend-stages.jsonl；先细分本方法及
        # _start_job_prepared 的锁、队列发布和持久化耗时，再保持原准入/幂等语义优化。
        async with self.thread_input_admission(session_id, thread_id):
            return await self._start_job_prepared(
                session_id,
                message,
                thread_id=thread_id,
                execution_binding=execution_binding,
                reserved_job_id=reserved_job_id,
                agent_id=agent_id,
                message_id=message_id,
                attachments=attachments,
                message_created_at=message_created_at,
                message_metadata=message_metadata,
                queue_dispatch_policy=queue_dispatch_policy,
            )

    async def _start_job_prepared(
        self,
        session_id: str,
        message: str,
        *,
        thread_id: str,
        execution_binding: ExecutionBinding | None = None,
        reserved_job_id: str | None = None,
        agent_id: str = "default",
        message_id: str,
        attachments: list[AttachmentRef] | None = None,
        message_created_at: str,
        message_metadata: dict[str, object] | None = None,
        queue_dispatch_policy: QueueDispatchPolicy = "after_execution",
    ) -> JobDispatchSnapshotDTO:
        self.assert_accepting_jobs()
        async with self._dispatch_lock:
            self._session_lifecycle_guard(session_id)
        import logging
        logger = logging.getLogger(__name__)
        logger.info(
            "[job_service] start_job: session_id=%s agent_id=%s "
            "message_length=%s job_id=%s",
            session_id,
            agent_id,
            len(message or ""),
            "pending",
        )
        if not message_id:
            raise ValueError("创建 Job 时必须传入已持久化的用户 message_id")
        if not message_created_at:
            raise ValueError("创建 Job 时必须传入用户消息的 message_created_at")
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("创建 Job 时必须传入权威 thread_id")
        if execution_binding is None:
            if reserved_job_id is not None:
                raise ValueError(
                    "未预留 execution binding 时不得单独预留 Job ID"
                )
            execution_binding = self.reserve_user_execution_identity()
        if isinstance(execution_binding, TurnExecutionIdentity):
            if reserved_job_id is not None:
                raise ValueError("普通用户 Job 的 Job ID 必须来自完整 execution identity")
            resolved_job_id = execution_binding.job_id
        elif isinstance(execution_binding, InternalExecutionIntent):
            if execution_binding.message_id != message_id:
                raise ValueError("internal execution intent 与当前消息 identity 不一致")
            resolved_job_id = (
                self.reserve_internal_job_id()
                if reserved_job_id is None
                else reserved_job_id
            )
        else:
            raise TypeError("Job execution binding 必须是 TurnExecutionIdentity 或 InternalExecutionIntent")
        # 新准入与冷恢复统一从持久队列装载；不在内存另行分配或插入顺序。
        async with self._pending_restore_locks.lock_for(session_id):
            job = self._jobs.get(resolved_job_id)
            if job is not None:
                if (job.session_id, job.thread_id, job.message_id, job.execution_binding,
                    job.message, job.attachments) != (
                    session_id, thread_id, message_id, execution_binding, message, list(attachments or []),
                ):
                    raise RuntimeError(f"预留 Job ID 已被其它消息占用: job_id={resolved_job_id}")
            else:
                job = JobState(
                    job_id=resolved_job_id, session_id=session_id, thread_id=thread_id,
                    message=message, message_id=message_id, attachments=list(attachments or []),
                    message_created_at=message_created_at, execution_binding=execution_binding,
                    agent_id=agent_id, status=JobStatus.accepted, queue_dispatch_policy=queue_dispatch_policy,
                    message_metadata=dict(message_metadata or {}), gateway_id=get_current_gateway_id(),
                    request_id=get_current_request_id(),
                )
                if self._input_owner is None:
                    raise RuntimeError("Job 准入必须注入 canonical input owner")
                job.queue_record = await run_sync_shielded(
                    self._input_owner.accept_job_input, job,
                    queue_input=ExecutionQueueInput(
                        execution_binding=execution_binding, message_id=message_id, agent_id=agent_id,
                        model_plan_id=job.message_metadata["backyard_model_plan_id"],
                        queue_dispatch_policy=queue_dispatch_policy, gateway_id=job.gateway_id,
                        request_id=job.request_id, created_at=message_created_at,
                    ),
                )
                frozen = job.queue_record.input
                job.agent_id, job.gateway_id, job.request_id = frozen.agent_id, frozen.gateway_id, frozen.request_id
                job.message_metadata["backyard_model_plan_id"] = frozen.model_plan_id
                job.queue_dispatch_policy = job.queue_record.queue_dispatch_policy
                self._jobs[resolved_job_id] = job
                if job.queue_record.phase == "terminal":
                    status_by_outcome = {"completed": JobStatus.completed, "completed_empty": JobStatus.completed,
                                         "cancelled": JobStatus.cancelled, "interrupted": JobStatus.timed_out,
                                         "failed": JobStatus.failed, "execution_lost": JobStatus.failed}
                    transition_job_status(job, status_by_outcome[job.queue_record.outcome])
                else:
                    await self._publish_job_created(job)
        if not self._is_terminal_status(job.status):
            self._control_service.notify_changed(session_id, thread_id)
            await self._refresh_pending(session_id, thread_id)
            await self._dispatch_next_queued_execution(session_id, thread_id=thread_id)
            await self._publish_pending(await self._pending_requests.list(session_id, thread_id=thread_id), reason="enqueued")
        async with self._dispatch_lock:
            return await self._existing_dispatch_snapshot(job)

    async def _publish_job_created(self, job: JobState, *, version: int | None = None) -> None:
        if self._bus is None or job.queue_record is None:
            raise RuntimeError("Job 创建事件缺少总线或持久队列身份")
        display = project_message_for_display(job.message, job.message_metadata)
        await self._bus.publish(
            job_id=job.job_id, event_type=EventType.JOB_CREATED,
            payload={
                "session_id": job.session_id, "thread_id": job.thread_id,
                "message": display.content, "agent_id": job.agent_id,
                "message_id": job.message_id, "message_created_at": job.message_created_at,
                "message_metadata": display.metadata,
                "execution_binding": asdict(job.execution_binding),
                "gateway_id": job.gateway_id, "request_id": job.request_id,
                "attachments": [
                    attachment.model_dump(mode="json", exclude={"data_url"})
                    for attachment in job.attachments if display.visible
                ],
                "queue_dispatch_policy": job.queue_dispatch_policy,
                "enqueue_sequence": job.queue_record.cursor.commit_id,
                "queue_snapshot_version": version if version is not None else await self._pending_requests.execution_queue.snapshot_version(
                    job.session_id, thread_id=job.thread_id,
                ),
            }, agent_id="job_service",
        )

    async def _existing_dispatch_snapshot(
        self,
        job: JobState, *, version: int | None = None,
    ) -> JobDispatchSnapshotDTO:
        if version is None:
            version = await self._pending_requests.execution_queue.snapshot_version(job.session_id, thread_id=job.thread_id)
        if self._is_terminal_status(job.status):
            return JobDispatchSnapshotDTO(
                session_id=job.session_id, thread_id=job.thread_id, job_id=job.job_id,
                job_status=job.status.value, queued_jobs_ahead=0, queued_job_count=0,
                pending_job_count=0, queue_snapshot_version=version,
            )
        queued_jobs_ahead, queued_job_count = (
            self._pending_queue.queued_job_position_and_count(
                job.session_id,
                job.thread_id,
                job.job_id,
            )
        )
        if queued_jobs_ahead is not None:
            active_job_id = self._thread_current_job.get((job.session_id, job.thread_id))
            return JobDispatchSnapshotDTO(
                session_id=job.session_id,
                thread_id=job.thread_id,
                job_id=job.job_id,
                job_status="queued",
                active_job_id=active_job_id,
                blocked_by_job_id=active_job_id,
                queued_jobs_ahead=queued_jobs_ahead,
                queued_job_count=queued_job_count,
                pending_job_count=queued_job_count + (1 if active_job_id else 0),
                queue_dispatch_policy=job.queue_dispatch_policy,
                enqueue_sequence=self._pending_queue.entry(job.job_id).enqueue_sequence,
                queue_snapshot_version=version,
            )
        if self._thread_current_job.get((job.session_id, job.thread_id)) != job.job_id:
            raise RuntimeError(
                "非终态 Job 既不在活动槽也不在持久队列: "
                f"job_id={job.job_id}, session_id={job.session_id}"
            )
        return JobDispatchSnapshotDTO(
            session_id=job.session_id,
            thread_id=job.thread_id,
            job_id=job.job_id,
            job_status="running",
            active_job_id=job.job_id,
            blocked_by_job_id=None,
            queued_jobs_ahead=0,
            queued_job_count=queued_job_count,
            pending_job_count=1 + queued_job_count,
            queue_dispatch_policy=None,
            queue_snapshot_version=version,
        )

    def _is_terminal_status(self, status: JobStatus) -> bool:
        return status in TERMINAL_JOB_STATUSES

    async def _persist_terminal_execution_status(
        self,
        job: PendingJob | ExecutionAdmission,
        status: str,
        *,
        failure: Mapping[str, object] | None = None,
    ) -> bool:
        writer = self._terminal_status_writer
        if writer is None:
            return False
        runtime = self._jobs.get(job.job_id)
        admission = None
        interrupt_request_id = None
        if status == "cancelled" and runtime is not None:
            if runtime.user_interrupt.request_id is not None:
                if runtime.queue_record is None:
                    raise RuntimeError(f"已接受中断的 Job 缺少执行准入: job_id={job.job_id}")
                candidate = runtime.queue_record.cursor.admission
                if candidate.turn_id is not None:
                    admission = candidate
                    interrupt_request_id = runtime.user_interrupt.request_id
            elif runtime.preserve_pause_on_exit and (failure is None or failure.get("code") != DISPATCH_REJECTED):
                status = "execution_lost"
        persisted = False

        async def converge() -> None:
            nonlocal persisted
            # 首次派发前就被取消时没有执行器收尾。原提示先交给 source owner，
            # 避免终态移出启动恢复队列后再也找不到未提交的提示。
            if admission is not None and runtime is not None and runtime.user_interrupt.persist_reminder is not None:
                await runtime.user_interrupt.persist_reminder()
            persisted = await asyncio.to_thread(
                writer.mark_job_terminal_status,
                session_id=job.session_id, thread_id=job.thread_id,
                job_id=job.job_id, status=status,
                interrupt_request_id=interrupt_request_id,
                failure=failure,
            )
            if not persisted:
                raise RuntimeError(f"已接受 Job 缺少 canonical terminal owner: job_id={job.job_id}")
            self._control_service.notify_changed(job.session_id, job.thread_id)
            # 显式中断只在原执行退出后发布，启动前被取消也经过这里。
            if admission is not None and self._publish_interrupt_terminal is not None:
                await self._publish_interrupt_terminal(writer, admission)

        await run_cleanup_shielded(converge)
        return persisted

    def bind_communication_withdrawal(
        self, settle: Callable[[str, str, tuple[str, ...]], Awaitable[None]],
    ) -> None:
        self._settle_communication_withdrawal = settle

    def bind_thread_settlement(
        self, *, wake_continuations: Callable[[str, str, str], bool], publish: Callable[[str, str, str, str | None], None],
        composer_prediction_enabled: Callable[[str], bool] | None = None,
        publish_idle: Callable[[str, str, str, str], None] | None = None,
        enter_activity: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self._wake_continuations = wake_continuations
        self._publish_thread_settled = publish
        self._composer_prediction_enabled = composer_prediction_enabled
        self._publish_thread_idle = publish_idle
        self._enter_thread_activity = enter_activity

    def pending_thread_settlements(self) -> dict[tuple[str, str], str]:
        """返回原队列已经确认没有直接派发后继的调度边界。"""
        return {key: job_id for key, (job_id, ready, _) in self._thread_settlements.items() if ready}

    def settle_threads_without_continuation(
        self, candidates: Mapping[tuple[str, str], str], deciding: AbstractSet[tuple[str, str]],
    ) -> None:
        publish = self._publish_thread_settled
        if publish is None:
            return
        for key, job_id in candidates.items():
            settlement = self._thread_settlements.get(key)
            if key in deciding or settlement is None or settlement[:2] != (job_id, True):
                continue
            del self._thread_settlements[key]
            if not self.thread_has_execution_slot(*key):
                idle = self.can_start_thread_derivation(*key)
                turn_id = settlement[2] if idle else None
                publish(*key, job_id, turn_id)
                if idle and self._publish_thread_idle is not None and (job := self._jobs.get(job_id)) is not None:
                    self._publish_thread_idle(*key, job_id, job.agent_id)

    def thread_has_execution_slot(self, session_id: str, thread_id: str) -> bool:
        return (session_id, thread_id) in self._thread_current_job

    def can_start_thread_derivation(self, session_id: str, thread_id: str) -> bool:
        """即时检查已有调度门，排队或正在登记的普通工作优先。"""
        key = (session_id, thread_id)
        return (
            not self.thread_has_execution_slot(*key)
            and not self._preparations.get(key)
            and self._pending_queue.peek_head(*key) is None
            and not self.advancement_paused(*key)
            and self._execution_open(*key)
        )

    async def claim_idle_thread_derivation(
        self, session_id: str, thread_id: str, claim: Callable[[], bool],
    ) -> bool:
        # 与普通输入受理共用 Thread 门；读权威队首期间不阻塞其他 Thread 的调度。
        async with self._thread_input_admission.hold(session_id, thread_id):
            try:
                if not self.accepting_jobs or not self.can_start_thread_derivation(session_id, thread_id):
                    return False
                if not await self.permits_idle_input(session_id, thread_id):
                    return False
                async with self._dispatch_lock:
                    return (self.accepting_jobs and self.can_start_thread_derivation(session_id, thread_id)
                            and claim())
            except (KeyError, NotFoundError):
                # 工作区到期索引允许读到刚删除的 Thread，不能重新打开它。
                return False

    def _start_job_task(self, job: JobState) -> None:
        self._thread_settlements.pop((job.session_id, job.thread_id), None)
        loop = asyncio.get_running_loop()

        def _task_done_callback(task):
            try:
                task.result()
            except asyncio.CancelledError:
                # 任务体尚未进入时，由回调交给同一取消收尾。
                if job.task is task and not self._is_terminal_status(job.status):
                    transition_job_status(job, JobStatus.cancelling)
                    self._spawn_finalization(self._finalize_cancelled_job(job), records_errors=True)
            except Exception as e:  # noqa: BLE001 - 诊断失败不能打断原 Job 终态结算。
                failure_message = report_failure(e, detail=execution_failure_message(e))
                if job.status == JobStatus.cancelling:
                    # 取消终态未提交：原 task 保留错误供 control/drain 读取，
                    # 不能发布业务失败或交还尚未结算的活动槽。
                    return
                if self._is_terminal_status(job.status):
                    # 已结算 Job 的派发或释放故障只进入诊断，不能再次发布业务终态。
                    return
                async def finalize_failure(error: Exception) -> None:
                    try:
                        await self._finalize_failed_job(job, error, failure_message)
                    finally:
                        await self._dispatch_after_execution(job)

                self._spawn_finalization(finalize_failure(e))

        # 每个 job 都是独立执行根，不能继承创建方工具调用中的 LangChain callback
        # 和 tracing ContextVar，否则跨会话 job 的模型事件会回流到发送方事件流。
        # 调度与终态接力只携带本次准入冻结的请求身份，排队后继另建自己的作用域。
        job_context = contextvars.Context()
        job_context.run(set_current_gateway_id, job.gateway_id)
        job_context.run(set_current_request_id, job.request_id)
        job.task = loop.create_task(
            self._run_job_background(job.job_id, job.session_id, job.message),
            context=job_context,
        )
        job.task.add_done_callback(_task_done_callback, context=job_context.copy())

    def owns_recovery_claim(self, record: ExecutionQueueRecord) -> bool:
        """同一 Thread 重试可复用已接管的原领取，禁止另一来源借用相同 Job ID。"""
        admission = record.cursor.admission
        job = self._jobs.get(admission.job_id)
        if job is None:
            return False
        if job.queue_claim is not None and job.queue_record is not None and job.queue_record.cursor.admission == admission:
            return True
        raise RuntimeError(f"活跃执行队列中的 Job owner 冲突: job_id={admission.job_id}")

    async def restore_active_job(self, job: JobState) -> None:
        """先保留原 thread 槽，再恢复 FIFO；启动阶段不提前执行工具。"""
        if job.queue_claim is None:
            raise ValueError("恢复 active Job 必须持有已验证的 durable claim 与 OS holder")
        job.restoring_execution = True
        async with self._dispatch_lock:
            self._session_lifecycle_guard(job.session_id)
            key = (job.session_id, job.thread_id)
            if job.job_id in self._jobs or key in self._thread_current_job:
                raise RuntimeError(f"恢复 active Job 发生 owner 冲突: {key!r}/{job.job_id}")
            self._jobs[job.job_id] = job
            self._thread_current_job[key] = job.job_id

    async def start_restored_executions(self, session_id: str, thread_id: str) -> int:
        """全部工作区 owner 就绪后从原 checkpoint 续接，不经过新消息准入。"""
        if not self.accepting_jobs:
            await self._refresh_pending(session_id, thread_id)
            self._deferred_dispatches.add((session_id, thread_id))
            return 0
        await self._restore_pending(session_id, thread_id)
        restored = [job for job in self._jobs.values() if job.restoring_execution and job.task is None
                    and (job.session_id, job.thread_id) == (session_id, thread_id)]
        started = 0
        for job in restored:
            async with self._queue_write_admission(job.session_id), self._dispatch_lock:
                if not self._execution_open(job.session_id, job.thread_id):
                    continue
                if self._thread_current_job.get((job.session_id, job.thread_id)) != job.job_id:
                    raise RuntimeError(f"恢复 Job 丢失原 thread active 槽: {job.job_id}")
                launch = await job.queue_claim.start()
                self._control_service.notify_changed(job.session_id, job.thread_id)
                job.started_dispatch = await self._existing_dispatch_snapshot(job, version=launch.revision)
                job.restoring_execution = False
                self._start_job_task(job)
                started += 1
        return started

    async def _finalize_cancelled_job(
        self, job: JobState, *, failure: Mapping[str, object] | None = None,
    ) -> None:
        """执行结束或未启动时，从同一入口提交取消并释放活动槽。"""
        async def finalize() -> None:
            try:
                async with self._dispatch_lock:
                    if job.status not in {JobStatus.cancelling, JobStatus.cancelled}:
                        raise RuntimeError(
                            f"取消收尾不能覆盖其它 Job 状态: job_id={job.job_id} status={job.status.value}"
                        )
                    if job.status == JobStatus.cancelling:
                        await self._persist_terminal_execution_status(job, "cancelled", failure=failure)
                        transition_job_status(
                            job, JobStatus.cancelled,
                            error_message=job.cancellation_reason or "任务被用户取消",
                        )
                        self._finalization_errors.pop(job.job_id, None)
                    else:
                        return
                try:
                    if self._bus is not None:
                        await self._bus.publish(
                            job_id=job.job_id,
                            event_type=EventType.JOB_CANCELLED,
                            payload={"session_id": job.session_id},
                            agent_id="job_service",
                        )
                finally:
                    # 权威终态已提交，通知故障不能扣住执行槽或队首。
                    await self._dispatch_after_execution(job)
            except Exception as error:
                self._finalization_errors.setdefault(job.job_id, error)
                raise

        await run_cleanup_shielded(finalize)

    async def _dispatch_after_execution(self, finished_job: JobState, *, has_final_text: bool = False) -> None:
        # 任何终态都是 after_execution 语义下的已提交终止边界；取消同样会把
        # Session 交还给队列，否则该会话的 FIFO 队首将永久无人消费。
        if finished_job.status not in TERMINAL_JOB_STATUSES:
            return

        await finished_job.close_claim()
        key = (finished_job.session_id, finished_job.thread_id)
        job_id = finished_job.job_id
        dispatching = (job_id, False, None)
        async with self._dispatch_lock:
            if self._thread_current_job.get(key) != job_id:
                return
            if finished_job.queue_record is None:
                raise RuntimeError("执行终态派发缺少原队列身份")
            del self._thread_current_job[key]
            self._control_service.notify_changed(*key)
            if self._publish_thread_settled is not None:
                self._thread_settlements[key] = dispatching
        started = False
        turn_id = None
        try:
            started = await self._dispatch_next_queued_execution(
                finished_job.session_id,
                thread_id=finished_job.thread_id,
                completed_execution_id=finished_job.queue_record.cursor.admission.execution_id,
            )
            if (has_final_text and finished_job.status in {JobStatus.completed, JobStatus.succeeded}
                    and isinstance(finished_job.execution_binding, TurnExecutionIdentity)
                    and self._composer_prediction_enabled is not None
                    and self._composer_prediction_enabled(finished_job.agent_id)):
                turn_id = finished_job.execution_binding.turn_id
        finally:
            if self._recovery is not None:
                self._recovery.changed(*key)
            if self._thread_settlements.get(key) == dispatching:
                del self._thread_settlements[key]
                if not started:
                    self._thread_settlements[key] = (job_id, True, turn_id)
                    if self._wake_continuations is not None and not self._wake_continuations(*key, job_id):
                        self.settle_threads_without_continuation({key: job_id}, set())

    async def _finalize_failed_job(self, job: JobState, error: Exception, failure_message: str) -> None:
        code = getattr(error, "code", None)
        if not isinstance(code, str) or not code:
            code = getattr(error, "reason", None)
        code = code if isinstance(code, str) and code else None
        failure = public_error(error, code=code or "execution_error", stage="agent_execution")
        await self._persist_terminal_execution_status(job, "failed", failure=failure)
        transition_job_status(job, JobStatus.failed, error_message=failure_message)
        if self._bus is not None:
            payload: dict[str, object] = {"session_id": job.session_id, "error": failure_message}
            if code is not None:
                payload["code"] = code
            await self._bus.publish(
                job_id=job.job_id, event_type=EventType.JOB_FAILED, payload=payload, agent_id="job_service",
            )

    async def _run_job_background(self, job_id: str, session_id: str, message: str):
        job = self._jobs[job_id]
        idle_timeout_seconds = self._job_idle_timeout_seconds
        finalization_grace_seconds = self._job_finalization_grace_seconds
        logger.info(
            "[job_service] _run_job_background begin: "
            "job_id=%s session_id=%s agent_id=%s message_length=%s",
            job_id,
            session_id,
            job.agent_id,
            len(message or ""),
        )
        heartbeat_task: asyncio.Task[None] | None = None
        startup_ready = asyncio.Event()
        cancelled = False
        cancellation_failure = None
        has_final_text = False

        try:
            if job.status == JobStatus.cancelling:
                raise asyncio.CancelledError
            if job.queue_record is not None and self._dispatch_guard is not None:
                reason = await self._dispatch_guard(job, job.queue_record)
                if reason is not None and await self._pending_requests.execution_queue.before_dispatch(job.queue_record):
                    # 复用取消终态与队列交还；不调用模型，也不另造“跳过”状态机。
                    job.cancellation_reason = reason
                    cancellation_failure = {"code": DISPATCH_REJECTED, "message": reason}
                    raise asyncio.CancelledError
            if job.status == JobStatus.cancelling:
                raise asyncio.CancelledError
            if self._enter_thread_activity is not None and job.queue_record is not None:
                await run_sync_shielded(
                    self._enter_thread_activity, session_id, job.thread_id, job.queue_record.cursor.admission.execution_id,
                )
            idle_timeout_seconds = self._resolve_job_idle_timeout_seconds()
            finalization_grace_seconds = self._resolve_finalization_grace_seconds(
                idle_timeout_seconds
            )
            transition_job_status(job, JobStatus.running)
            job.progress = max(job.progress, 1)
            job.current_step = "agent_execution"

            if self._bus is not None:
                await self._bus.publish(
                    job_id=job_id,
                    event_type=EventType.JOB_STARTED,
                    payload={
                        "session_id": session_id,
                        "thread_id": job.thread_id,
                        "dispatch": job.started_dispatch.model_dump(mode="json"),
                    },
                    agent_id="job_service",
                )

            # 发布启动事件期间，停机可以先登记取消，再广播打断。
            if job.status == JobStatus.cancelling:
                raise asyncio.CancelledError
            runtime_state = JobRuntimeState(
                job_id=job.job_id,
                session_id=job.session_id,
                thread_id=job.thread_id,
                message=job.message,
                agent_id=job.agent_id,
                message_id=job.message_id,
                attachments=list(job.attachments),
                message_created_at=job.message_created_at,
                execution_binding=job.execution_binding,
                message_metadata=dict(job.message_metadata),
                gateway_id=job.gateway_id,
                request_id=job.request_id,
                resume_checkpoint_id=job.resume_checkpoint_id,
                execution_pause=job.execution_pause,
                status=job.status,
                progress=job.progress,
                current_step=job.current_step,
                error_message=job.error_message,
                created_at=job.created_at,
                updated_at=job.updated_at,
                ended_at=job.ended_at,
                task=job.task,
            )

            pause = job.execution_pause
            pause.record_progress()

            def idle_deadline() -> float:
                idle = pause.last_progress + idle_timeout_seconds
                operation = pause.latest_operation_deadline
                return idle if operation is None else max(idle, operation)

            def report_progress(step: str) -> None:
                if job.status in TERMINAL_JOB_STATUSES:
                    return
                normalized_step = step.strip()
                if not normalized_step:
                    raise ValueError("Job 进度事件缺少 current_step")
                now = datetime.now()  # noqa: DTZ005
                runtime_state.progress = min(99, max(runtime_state.progress + 1, 1))
                runtime_state.current_step = normalized_step
                runtime_state.updated_at = now
                job.progress = max(job.progress, runtime_state.progress)
                job.current_step = normalized_step
                job.updated_at = now
                # agent_start 只是 AgentExecutionService 已进入执行函数的通知，
                # 此时 runtime/checkpoint/provider 仍可能尚未真正推进。只有首个
                # 可观察的模型或工具事件到达后，才算通过 Job 启动 watchdog。
                real_progress = _is_progress_step(normalized_step)
                if normalized_step == "agent_loop_ready" or real_progress:
                    startup_ready.set()
                if real_progress:
                    # 生命周期通知与心跳不延长空闲预算。
                    pause.record_progress()

            runtime_state.progress_reporter = report_progress
            heartbeat_task = asyncio.create_task(
                self._touch_active_job(job, runtime_state),
            )

            execution_context = job.preparation.context if job.preparation is not None else contextvars.Context()
            execution_context.run(current_job_interrupt.set, job.user_interrupt)
            execution_task = asyncio.create_task(
                self._job_executor.run(runtime_state),
                context=execution_context,
            )
            job.execution_task = execution_task

            def release_execution(completed: asyncio.Task) -> None:
                # 只保留仍需排空的执行根，避免历史 Job 留住结果或异常栈。
                if job.execution_task is completed:
                    job.execution_task = None

            execution_task.add_done_callback(release_execution)
            idle_timeout_task = asyncio.create_task(
                pause.sleep_until(idle_deadline),
                context=contextvars.Context(),
            )
            startup_timeout_task = asyncio.create_task(
                job.execution_pause.sleep_active(self._job_startup_timeout_seconds),
                context=contextvars.Context(),
            )
            startup_ready_task = asyncio.create_task(startup_ready.wait())
            try:
                done, _ = await asyncio.wait(
                    {execution_task, idle_timeout_task, startup_timeout_task, startup_ready_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if execution_task in done:
                    execution_task.result()
                elif startup_ready.is_set():
                    startup_timeout_task.cancel()
                    await asyncio.gather(startup_timeout_task, return_exceptions=True)
                    while True:
                        done, _ = await asyncio.wait(
                            {execution_task, idle_timeout_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if execution_task in done:
                            execution_task.result()
                            break
                        expired_deadline = idle_deadline()
                        if expired_deadline <= pause.clock() and await self._await_finalizing_execution(
                            execution_task,
                            job,
                            idle_deadline=idle_deadline,
                            expired_deadline=expired_deadline,
                            idle_timeout_seconds=idle_timeout_seconds,
                            finalization_grace_seconds=finalization_grace_seconds,
                            protected_operations_settled=runtime_state.protected_operations_settled,
                        ):
                            break
                        idle_timeout_task = asyncio.create_task(pause.sleep_until(idle_deadline))
                elif startup_timeout_task in done:
                    await self._cancel_execution_task(
                        execution_task,
                        reason="job_startup_timeout",
                        job_id=job.job_id,
                        protected_operations_settled=runtime_state.protected_operations_settled,
                    )
                    raise JobStartupTimeoutError(
                        "Job 启动超过等待 AgentLoop 的上限: "
                        f"job_id={job.job_id}, session_id={job.session_id}, "
                        f"timeout_seconds={self._job_startup_timeout_seconds:g}"
                    )
                else:
                    await self._cancel_execution_task(
                        execution_task,
                        reason="job_timeout",
                        job_id=job.job_id,
                        protected_operations_settled=runtime_state.protected_operations_settled,
                    )
                    raise JobIdleTimeoutError(
                        f"Job 连续 {idle_timeout_seconds:g} 秒没有真实进展，已停止: "
                        f"job_id={job.job_id}, session_id={job.session_id}"
                    )
            except asyncio.CancelledError:
                if not execution_task.done():
                    await self._cancel_execution_task(
                        execution_task,
                        reason="job_cancelled",
                        job_id=job.job_id,
                        protected_operations_settled=runtime_state.protected_operations_settled,
                        confirm_exit=job.user_interrupt.request_id is not None,
                    )
                raise
            finally:
                idle_timeout_task.cancel()
                startup_timeout_task.cancel()
                startup_ready_task.cancel()
                await asyncio.gather(
                    idle_timeout_task,
                    startup_timeout_task,
                    startup_ready_task,
                    return_exceptions=True,
                )
            final_text = execution_task.result()
            has_final_text = isinstance(final_text, str) and bool(final_text.strip())
            transition_job_status(job, JobStatus.completed)
            job.progress = 100
            job.current_step = None
        except asyncio.CancelledError:
            transition_job_status(job, JobStatus.cancelling)
            cancelled = True
        except (JobIdleTimeoutError, JobStartupTimeoutError) as error:
            if isinstance(error, JobStartupTimeoutError):
                timeout_code = "job_startup_timeout"
                timeout_seconds = self._job_startup_timeout_seconds
                failure_message = f"Job 启动超过 {timeout_seconds:g} 秒，未进入 AgentLoop"
            else:
                timeout_code = "job_timeout"
                timeout_seconds = idle_timeout_seconds
                failure_message = f"Job 连续 {timeout_seconds:g} 秒没有真实进展，已停止"
            await self._persist_terminal_execution_status(
                job, "timed_out", failure={"code": timeout_code, "message": failure_message},
            )
            transition_job_status(
                job,
                JobStatus.timed_out,
                error_message=str(error),
            )
            job.current_step = None
            if self._bus is not None:
                await self._bus.publish(
                    job_id=job_id,
                    event_type=EventType.JOB_FAILED,
                    payload={
                        "session_id": session_id,
                        "error": str(error),
                        "code": timeout_code,
                        "timeout_seconds": timeout_seconds,
                    },
                    agent_id="job_service",
                )
        except Exception as error:  # noqa: BLE001 - 保留原错误并完成 canonical 与 Job 终态。
            failure_message = report_failure(error, detail=execution_failure_message(error))
            await self._finalize_failed_job(job, error, failure_message)
        finally:
            async def release_job() -> None:
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    await asyncio.gather(heartbeat_task, return_exceptions=True)
                if cancelled:
                    await self._finalize_cancelled_job(job, failure=cancellation_failure)
                else:
                    await self._dispatch_after_execution(job, has_final_text=has_final_text)

            await run_cleanup_shielded(release_job)

    async def _await_finalizing_execution(
        self,
        execution_task: asyncio.Task,
        job: JobState,
        *,
        idle_deadline: Callable[[], float],
        expired_deadline: float,
        idle_timeout_seconds: float,
        finalization_grace_seconds: float,
        protected_operations_settled: asyncio.Event,
    ) -> bool:
        """给执行有限收尾时间。有新进展或有效操作时回到空闲监督。"""
        current_step = job.current_step
        if current_step == "model":
            finalizing_step = "model_finalizing"
        elif isinstance(current_step, str) and current_step.startswith("tool:"):
            finalizing_step = "tool_finalizing"
        else:
            finalizing_step = "execution_finalizing"
        job.current_step = finalizing_step
        job.updated_at = datetime.now()  # noqa: DTZ005
        logger.warning(
            "[job_service] idle timeout reached; waiting for execution finalization: "
            "job_id=%s current_step=%s grace_seconds=%s",
            job.job_id,
            current_step,
            finalization_grace_seconds,
        )
        pause = job.execution_pause
        grace_deadline = pause.clock() + finalization_grace_seconds
        timer = asyncio.create_task(pause.sleep_until(
            lambda: grace_deadline if idle_deadline() <= expired_deadline else pause.clock(),
        ))
        try:
            await asyncio.wait(
                {execution_task, timer}, return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
        if execution_task.done():
            execution_task.result()
            return True
        if idle_deadline() > expired_deadline:
            if job.current_step == finalizing_step:
                job.current_step = current_step
            return False

        await self._cancel_execution_task(
            execution_task,
            reason="job_timeout",
            job_id=job.job_id,
            protected_operations_settled=protected_operations_settled,
        )
        raise JobIdleTimeoutError(
            f"Job 连续 {idle_timeout_seconds:g} 秒没有真实进展，"
            f"收尾窗口 {finalization_grace_seconds:g} 秒后仍无结果: "
            f"job_id={job.job_id}, session_id={job.session_id}"
        )

    async def _cancel_execution_task(
        self,
        execution_task: asyncio.Task,
        *,
        reason: str,
        job_id: str,
        protected_operations_settled: asyncio.Event,
        confirm_exit: bool = False,
    ) -> bool:
        """普通执行器两轮有界取消；真实 writer/cleanup 未排空时保留运行槽。"""
        async def cancel_and_wait() -> bool:
            if execution_task.done():
                return True
            for cancellation_reason in (reason, f"{reason}:force"):
                execution_task.cancel(cancellation_reason)
                done, _ = await asyncio.wait(
                    {execution_task}, timeout=self._execution_cancel_timeout_seconds,
                )
                if execution_task in done:
                    return True
            if not protected_operations_settled.is_set():
                logger.warning(
                    "Job 取消正在等待真实持久化或清理完成: job_id=%s reason=%s",
                    job_id, reason,
                )
                settlement_task = asyncio.create_task(protected_operations_settled.wait())
                try:
                    await asyncio.wait(
                        {execution_task, settlement_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    settlement_task.cancel()
                    await asyncio.gather(settlement_task, return_exceptions=True)
            if not execution_task.done():
                logger.critical(
                    "执行器在两轮取消后仍未退出；受保护操作已排空: job_id=%s reason=%s",
                    job_id, reason,
                )
                if confirm_exit:
                    # 停止请求可以超时，但原 Job 继续等真实退出，期间不发布已中断。
                    await asyncio.wait({execution_task})
            return execution_task.done()

        cancellation_task = asyncio.create_task(cancel_and_wait())
        try:
            return await asyncio.shield(cancellation_task)
        except asyncio.CancelledError:
            async def settle_cancellation() -> None:
                await cancellation_task

            await run_cleanup_shielded(settle_cancellation)
            raise

    @staticmethod
    async def _touch_active_job(
        job: JobState,
        runtime_state: JobRuntimeState,
    ) -> None:
        """在执行器没有事件时仍更新可观察的 Job 活跃时间。"""
        while True:
            await asyncio.sleep(1)
            if job.status not in HEARTBEAT_TRACKED_JOB_STATUSES:
                return
            job.progress = max(job.progress, runtime_state.progress)
            if runtime_state.current_step is not None:
                job.current_step = runtime_state.current_step
            job.updated_at = datetime.now()  # noqa: DTZ005

    async def _restore_pending(self, session_id: str, thread_id: str) -> None:
        async def restore_prepared() -> None:
            # 装载、落盘和启动队首共享同一个取消边界，结算后才能释放 preparation。
            restore = asyncio.create_task(self._restore_pending_loaded(session_id, thread_id))
            try:
                await asyncio.shield(restore)
            except asyncio.CancelledError:
                async def settle_restore() -> None:
                    await restore

                await run_cleanup_shielded(settle_restore)
                raise

        await self.run_session_preparation(
            session_id,
            restore_prepared,
            require_open_admission=False,
        )

    async def _refresh_pending(self, session_id: str, thread_id: str | None = None) -> ExecutionQueueLoad:
        """只刷新权威队列镜像，不领取、恢复执行或产生调度边界。"""
        async def refresh_prepared() -> ExecutionQueueLoad:
            async with self._pending_restore_locks.lock_for(session_id):
                reordered = self._pending_refreshes[session_id] = asyncio.Event()
                try:
                    while True:
                        reordered.clear()
                        loaded = (await self._pending_requests.load(session_id) if thread_id is None
                                  else await self._pending_requests.execution_queue.load(session_id, thread_id=thread_id))
                        if await self._load_pending_records(session_id, loaded, reordered=reordered, thread_id=thread_id):
                            return loaded
                finally:
                    del self._pending_refreshes[session_id]

        return await self.run_session_preparation(
            session_id, refresh_prepared, require_open_admission=False,
        )

    async def _restore_pending_loaded(self, session_id: str, thread_id: str) -> None:
        loaded = await self._refresh_pending(session_id, thread_id)
        await self._dispatch_loaded_pending(session_id, loaded, thread_id=thread_id)

    async def _dispatch_loaded_pending(
        self, session_id: str, loaded: ExecutionQueueLoad, *, thread_id: str | None = None,
    ) -> None:
        """显式启动／变更入口按原终态重评；查询只调用 refresh。"""
        targets = dict.fromkeys(
            entry.thread_id if isinstance(entry, ComposerPendingRecord) else entry.cursor.admission.thread_id
            for entry in loaded.entries
        )
        async with self._dispatch_lock:
            for (owner_session_id, owner_thread_id), job_id in self._thread_current_job.items():
                if owner_session_id == session_id and self._pending_dispatch_unstarted(self._jobs[job_id]):
                    targets.setdefault(owner_thread_id, None)
        for target in targets:
            # 在途的用户队首准备会复核队列并推进后继。撤回不等待旧的凭据请求。
            if (thread_id is None or target == thread_id) and (session_id, target) not in self._preparing_heads:
                await self._dispatch_next_queued_execution(session_id, thread_id=target)

    @staticmethod
    def _loaded_job(record: PendingRequestDTO, queued: ExecutionQueueRecord, *, status: JobStatus = JobStatus.accepted) -> JobState:
        if record.job_id is None or record.execution_binding is None:
            raise RuntimeError("装载 Job 时缺少已领取执行身份")
        return JobState(
            job_id=record.job_id,
            session_id=record.session_id,
            thread_id=record.thread_id,
            message=record.content,
            message_id=record.message_id,
            message_created_at=record.message_created_at,
            execution_binding=record.execution_binding,
            agent_id=record.agent_id,
            # 恢复的 Job 沿用创建时持久化的真实 gateway_id（独立执行根，
            # MUST 显式携带），使重启后队首 Job 在 gateway 层可解析；
            # 缺该字段的老数据由 PendingRequestDTO 校验直接拒绝，不静默补齐。
            gateway_id=record.gateway_id,
            # 恢复的 Job 沿用创建时持久化的权威 request_id（独立执行根，
            # MUST 显式携带），使重启后 job 下游能沿用同一请求 ID。
            request_id=record.request_id,
            status=status,
            message_metadata=dict(record.message_metadata),
            attachments=list(record.attachments),
            created_at=record.created_at,
            updated_at=record.updated_at,
            queue_dispatch_policy=queued.queue_dispatch_policy, queue_record=queued,
        )

    async def _load_pending_records(
        self, session_id: str, loaded: ExecutionQueueLoad, *, deleting: bool = False,
        reordered: asyncio.Event | None = None, thread_id: str | None = None,
    ) -> bool:
        """刷新持久队列投影，保留原活动槽、Job 与 sibling task。"""
        # 原快照已联查 canonical outcome 并校验 phase；不把同次恢复拆成多次读。
        # 已持有的 Job 保留其不可变输入；只有冷恢复才经原 reader 读取正文。
        # I/O 不持调度锁；重新取得锁后仍检查原 Job 的身份及最新运行状态。
        inputs = {
            record.cursor.admission.job_id: await self._pending_requests.execution_queue.read_input(
                record, position=position, snapshot_version=loaded.snapshot_version,
            )
            for position, record in enumerate(loaded.records)
            if record.cursor.admission.job_id not in self._jobs
        }
        async with self._dispatch_lock:
            # 读盘期间若重排已提交，不能把旧顺序重新发布给领取者。
            if reordered is not None and reordered.is_set():
                return False
            if self._control_closed(session_id) and not deleting:
                raise RuntimeError(
                    f"会话正在删除，拒绝恢复待处理队列: {session_id}"
                )
            restored: list[QueueEntry] = []
            for queued in loaded.records:
                admission = queued.cursor.admission
                existing = self._jobs.get(admission.job_id)
                if existing is not None and existing.status not in {JobStatus.accepted, JobStatus.queued}:
                    continue
                if existing is None:
                    record = inputs[admission.job_id]
                    self._jobs[record.job_id] = self._loaded_job(record, queued)
                else:
                    if (existing.session_id, existing.thread_id, existing.message_id, existing.execution_binding) != (
                        admission.session_id, admission.thread_id, queued.input.message_id, queued.input.execution_binding,
                    ):
                        raise RuntimeError("已加载的 Job 与持久队列 identity 冲突")
                    existing.queue_record = queued
                    existing.queue_dispatch_policy = queued.queue_dispatch_policy
                restored.append(
                    QueueEntry(
                        job_id=admission.job_id,
                        thread_id=admission.thread_id,
                        enqueue_sequence=queued.cursor.commit_id,
                        queue_dispatch_policy=queued.queue_dispatch_policy,
                    )
                )
            if thread_id is None:
                self._pending_queue.clear(session_id)
            self._pending_queue.restore(
                session_id,
                restored, thread_id=thread_id,
                queue_snapshot_version=loaded.snapshot_version,
            )
            # 准入已落盘不代表 FIFO 已发布；装载失败时仍由原 accepted Job 接受取消和排空。
            for entry in restored:
                job = self._jobs[entry.job_id]
                if job.status == JobStatus.accepted:
                    transition_job_status(job, JobStatus.queued)
            return True

    async def _publish_pending(
        self,
        snapshot: PendingRequestListDTO,
        reason: str,
    ) -> None:
        event_job_id = snapshot.active_job_id
        if snapshot.thread_id is not None:
            self._control_service.notify_changed(snapshot.session_id, snapshot.thread_id)
            if self._recovery is not None:
                self._recovery.changed(snapshot.session_id, snapshot.thread_id)
        if event_job_id is None and snapshot.requests:
            event_job_id = snapshot.requests[0].job_id
        if event_job_id is None or self._bus is None:
            return
        head = snapshot.requests[0] if snapshot.requests else None
        boundary = (
            reason.removeprefix("boundary_")
            if reason.startswith("boundary_")
            else None
        )
        await self._bus.publish(
            job_id=event_job_id,
            event_type=EventType.STATUS_CHANGE,
            payload={
                "status": "running" if snapshot.active_job_id else "queued",
                "reason": reason,
                "session_id": snapshot.session_id,
                "message_id": head.message_id if head is not None else None,
                "enqueue_sequence": head.enqueue_sequence if head is not None else None,
                "queue_dispatch_policy": head.queue_dispatch_policy if head is not None else None,
                "boundary": boundary,
                "queue_snapshot_version": snapshot.snapshot_version,
            },
            agent_id="job_service",
        )

    @staticmethod
    def _pending_dispatch_unstarted(job: JobState) -> bool:
        """活动槽已保留但尚未创建执行任务；checkpoint 续接由启动 owner 处理。"""
        return (
            job.status == JobStatus.running
            and job.task is None
            and job.resume_checkpoint_id is None
            and not job.restoring_execution
        )

    async def _dispatch_next_queued_execution(
        self,
        session_id: str,
        *,
        thread_id: str,
        completed_execution_id: str | None = None,
    ) -> ExecutionQueueStart | None:
        # 请求取消不能先释放写准入，或丢掉已落盘的 claim 与本地活动槽的交接。
        dispatch = asyncio.create_task(self._dispatch_queued_execution(
            session_id, thread_id=thread_id, completed_execution_id=completed_execution_id,
        ))
        try:
            return await asyncio.shield(dispatch)
        except asyncio.CancelledError:
            async def settle_dispatch() -> None:
                await dispatch

            await run_cleanup_shielded(settle_dispatch)
            raise

    @asynccontextmanager
    async def _queue_dispatch_admission(self, session_id: str) -> AsyncIterator[bool]:
        # 只处理新派发被拒绝；领取、启动和锁释放出错仍按原样报告。
        async with AsyncExitStack() as scope:
            try:
                await scope.enter_async_context(self._queue_write_admission(session_id))
            except SessionDeletionPendingError:
                yield False
                return
            async with self._dispatch_lock:
                yield True

    async def _dispatch_queued_execution(
        self, session_id: str, *, thread_id: str, completed_execution_id: str | None,
    ) -> ExecutionQueueStart | None:
        key = (session_id, thread_id)
        async with self._pending_dispatch_locks.lock_for(f"{session_id}/{thread_id}"), AsyncExitStack() as resources:
            self._deferred_dispatches.discard(key)
            if retry_handle := self._queue_retry_handles.pop(key, None):
                retry_handle.cancel()
            while True:
                await resources.aclose()
                preparation = None
                preparation_failed = False
                user_head = False
                if self._admission_state == "stopping":
                    return None
                current_job = self._jobs.get(self._thread_current_job.get(key, ""))
                queue = self._pending_requests.execution_queue
                head = None
                if (current_job is None or self._is_terminal_status(current_job.status)) and (
                    self._execution_open(session_id, thread_id) and not self.advancement_paused(session_id, thread_id)
                ):
                    head = await queue.head(session_id, thread_id)
                # 命名密钥解析可能跨 Gateway；不持工作区调度锁或 Session 写锁等待。
                model_wait = None
                if head is not None:
                    frozen = head.projection_input if isinstance(head, ComposerPendingRecord) else head.input
                    assert frozen is not None
                    # 仅在冷却检查或准备实际挂起时发布待发投影。
                    pending = asyncio.get_running_loop().call_soon(
                        self._control_service.notify_changed, session_id, thread_id,
                    )
                    user_head = isinstance(head, ComposerPendingRecord) and head.source == "user" and not head.background_result
                    if user_head:
                        self._preparing_heads.add(key)
                        resources.callback(self._preparing_heads.discard, key)
                    try:
                        # 冷却判定也可能等待远端凭据，与装配共用用户输入的启动预算。
                        async with asyncio.timeout(self._job_startup_timeout_seconds if user_head else None):
                            if self._model_queue_wait is not None:
                                model_wait = await self._model_queue_wait(frozen)
                            if model_wait is None and user_head and self._prepare_composer is not None:
                                preparation = await self._prepare_composer(head)
                                if preparation is None:
                                    continue  # 准备期间配置已发布，重新读取权威队首。
                                resources.callback(preparation.release)
                    except Exception as error:
                        if not user_head:
                            raise
                        preparation_failed = True
                        report_failure(error, detail=(
                            f"用户输入准备失败，保留队首: session_id={session_id}, thread_id={thread_id}, "
                            f"message_id={head.message_id}, {execution_failure_message(error)}"
                        ))
                    finally:
                        pending.cancel()
                async with self._queue_dispatch_admission(session_id) as admitted:
                    if not admitted or not self._execution_open(session_id, thread_id) or self.advancement_paused(session_id, thread_id):
                        return None
                    current_job = self._jobs.get(self._thread_current_job.get(key, ""))
                    if current_job is not None and not self._is_terminal_status(current_job.status):
                        if not self._pending_dispatch_unstarted(current_job):
                            return None
                        next_job = current_job
                        break
                    if head is None:
                        self._thread_current_job.pop(key, None)
                        self._pending_requests.clear_head_wait(session_id, thread_id)
                        return None
                    if user_head:
                        if key not in self._preparing_heads:
                            return None
                        self._preparing_heads.remove(key)
                    if preparation is not None and not preparation.is_current():
                        continue
                    if preparation_failed:
                        assert isinstance(head, ComposerPendingRecord)
                        # 预备期间允许编辑、撤回或重排。只暂停仍在队首的同一次提交。
                        await self._control_service.pause_pending_thread(
                            session_id, thread_id, expected_head=head.operation_id,
                            completed_execution_id=completed_execution_id,
                        )
                        if not self.advancement_paused(session_id, thread_id) and await queue.head(session_id, thread_id) != head:
                            continue
                        return None
                    message_id = head.message_id if isinstance(head, ComposerPendingRecord) else head.input.message_id
                    candidate = None
                    if isinstance(head, ExecutionQueueRecord):
                        candidate = self._jobs.get(head.cursor.admission.job_id)
                        if candidate is None or candidate.status != JobStatus.queued:
                            # 已冻结的内部工作由原 wakeup 恢复或发布到驻留 Job 后唤醒。
                            return None
                    reason = self._dispatch_waiting_reason(head) if self._dispatch_waiting_reason is not None else None
                    if reason is not None or model_wait is not None:
                        if await queue.head(session_id, thread_id) != head:
                            continue
                        if reason is None:
                            assert model_wait is not None
                            self._set_queue_waiting(session_id, thread_id, message_id, "等待模型恢复",
                                                    PendingModelWaitDTO(retry_at=model_wait.retry_at))
                            self._schedule_model_queue_retry(key, model_wait)
                        else:
                            self._set_queue_waiting(session_id, thread_id, message_id, reason)
                            self._deferred_dispatches.add(key)
                        return None
                    claim = await queue.claim(head, completed_execution_id=completed_execution_id)
                    if claim is None:
                        # 来源失效或显式撤回后接着检查后继。暂不可采用时等原 owner 唤醒。
                        if await queue.head(session_id, thread_id) != head:
                            continue
                        if candidate is None:
                            self._deferred_dispatches.add(key)
                            self._set_queue_waiting(session_id, thread_id, message_id, "等待派发条件就绪")
                        else:
                            self._set_queue_waiting(session_id, thread_id, message_id, "等待当前执行结束")
                        return None
                    self._pending_requests.clear_head_wait(session_id, thread_id)
                    if candidate is None:
                        try:
                            claimed = claim.record
                            projected = claim.take_composer_input()
                            next_job = self._loaded_job(projected, claimed, status=JobStatus.running)
                            next_job.queue_claim = claim
                            next_job.preparation = preparation
                            self._jobs[next_job.job_id] = next_job
                            self._thread_current_job[key] = next_job.job_id
                            resources.pop_all()
                        except BaseException:
                            await claim.close()
                            raise
                        # 只有首次提升为真正的独立执行才发创建事件；入队和轮内补充不伪造 Job。
                        await self._publish_job_created(next_job, version=projected.snapshot_version)
                        break
                    candidate.queue_claim = claim
                    candidate.queue_record = claim.record
                    pending = self._pending_queue.remove(session_id, candidate.job_id)
                    self._thread_current_job[key] = candidate.job_id
                    candidate.queue_dispatch_policy = pending.queue_dispatch_policy
                    candidate.queue_dispatch_boundary = None
                    transition_job_status(candidate, JobStatus.running)
                    next_job = candidate
                break
            # durable claim 不随 FIFO 镜像移除；任务创建失败仍沿原 Job 重试。
            # 启动提交后只发布当前 Thread 的版本，聚合版本留给会话级查询。
            async with self._queue_dispatch_admission(session_id) as admitted:
                if (
                    not admitted
                    or not self._execution_open(session_id, thread_id)
                    or self.advancement_paused(session_id, thread_id)
                    or self._thread_current_job.get((session_id, thread_id)) != next_job.job_id
                    or not self._pending_dispatch_unstarted(next_job)
                ):
                    return None
                if next_job.queue_claim is None:
                    raise RuntimeError("启动 Job 缺少持久 claim 与 OS holder")
                try:
                    started = await next_job.queue_claim.start(completed_execution_id=completed_execution_id)
                except QueueOrderConflictError:
                    return None
                self._control_service.notify_changed(session_id, thread_id)
                next_job.started_dispatch = await self._existing_dispatch_snapshot(next_job, version=started.revision)
                self._start_job_task(next_job)
                return started

    def _set_queue_waiting(
        self, session_id: str, thread_id: str, message_id: str, reason: str, model_wait: PendingModelWaitDTO | None = None,
    ) -> None:
        if self._pending_requests.set_head_wait(session_id, thread_id, message_id, reason, model_wait):
            self._control_service.notify_changed(session_id, thread_id)

    def _cancel_queue_retries(self, session_id: str, thread_id: str | None) -> None:
        for key in tuple(self._queue_retry_handles):
            if key[0] == session_id and (thread_id is None or key[1] == thread_id):
                self._queue_retry_handles.pop(key).cancel()

    def _schedule_model_queue_retry(self, key: tuple[str, str], wait: QueuedModelWait) -> None:
        async def dispatch() -> None:
            if self._queue_retry_handles.get(key) is not retry:
                return
            session_id, thread_id = key
            try:
                await self.run_session_preparation(
                    session_id,
                    lambda: self._dispatch_next_queued_execution(session_id, thread_id=thread_id),
                    thread_id=thread_id,
                )
            except JobAdmissionClosedError:
                # 排空期间保留原队首；撤销排空时由 open_admission 重新唤醒。
                return
            except (NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError):
                # 定时唤醒与归档、停止或删除并发时，尊重原生命周期准入。
                if self._queue_retry_handles.get(key) is retry:
                    self._queue_retry_handles.pop(key).cancel()

        def wake() -> None:
            if self._queue_retry_handles.get(key) is retry and self._admission_state == "open" and not retry.timer.cancelled():
                retry.cancel()
                self._spawn_finalization(dispatch())

        loop = asyncio.get_running_loop()
        timer = loop.call_later(wait.delay, wake, context=contextvars.Context())
        unsubscribe = (wait.subscribe_recovery(lambda: loop.call_soon_threadsafe(wake, context=contextvars.Context()))
                       if wait.subscribe_recovery else None)
        retry = _QueueRetry(timer, unsubscribe)
        self._queue_retry_handles[key] = retry

    async def notify_execution_boundary(
        self,
        session_id: str,
        boundary: QueueDispatchBoundary,
        *,
        thread_id: str,
        execution_id: str,
    ) -> PendingRequestListDTO:
        """精确终态通知只唤醒原领取 owner，不赋予或保存另一份派发边界。"""
        if boundary not in {"execution_finished", "execution_interrupted"}:
            raise ValueError(f"执行终态通知边界非法: {boundary}")
        await self._refresh_pending(session_id, thread_id)
        await self._dispatch_next_queued_execution(
            session_id,
            thread_id=thread_id,
            completed_execution_id=execution_id,
        )
        snapshot = await self._pending_requests.list(session_id)
        await self._publish_pending(snapshot, f"boundary_{boundary}")
        return snapshot
