from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import AbstractAsyncContextManager
from typing import Protocol, TypeVar, runtime_checkable

from app.core.session_interrupt_state import JobInterrupt
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionBinding,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import (
    ComposerQueueReceipt,
    ExecutionQueuePause,
)
from app.domain.session_stop import SessionStopPolicy, ThreadInterruptBinding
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
    PendingRequestListDTO,
    PendingRequestSummaryListDTO,
    PendingRequestWithdrawalDTO,
    QueueDispatchBoundary,
    QueueDispatchPolicy,
)

T = TypeVar("T")


class ThreadNotIdleError(RuntimeError):
    """线程仍有挡住 checkpoint 修改的执行。"""


@runtime_checkable
class JobServiceProtocol(Protocol):
    async def dispatch_composer_input(self, session_id: str, thread_id: str) -> ComposerQueueReceipt | None: ...

    def advancement_paused(self, session_id: str, thread_id: str) -> bool: ...
    def thread_has_execution_slot(self, session_id: str, thread_id: str) -> bool: ...
    def running_thread_jobs(self) -> tuple[tuple[str, str, str], ...]: ...

    def can_start_thread_derivation(self, session_id: str, thread_id: str) -> bool: ...

    async def claim_idle_thread_derivation(
        self, session_id: str, thread_id: str, claim: Callable[[], bool],
    ) -> bool: ...

    def pending_thread_settlements(self) -> dict[tuple[str, str], str]: ...

    def settle_threads_without_continuation(
        self, candidates: Mapping[tuple[str, str], str], deciding: AbstractSet[tuple[str, str]],
    ) -> None: ...

    def stream_thread_control(
        self, session_id: str, thread_id: str, *,
        admit: Callable[[], AbstractAsyncContextManager[None]],
    ) -> AsyncIterator[ThreadExecutionControlDTO | PendingRequestListDTO]: ...

    async def thread_control_snapshot(self, session_id: str, thread_id: str) -> ThreadExecutionControlDTO: ...

    async def control_thread_advancement(
        self, session_id: str, thread_id: str, *, action: str,
        expected_execution_id: str | None = None, expected_pause_id: str | None = None,
        operation_id: str | None = None,
        resume_execution: Callable[[ExecutionQueuePause], Awaitable[str]] | None = None,
    ) -> ThreadExecutionControlDTO: ...

    def restore_paused_threads(self, pauses: tuple[ExecutionQueuePause, ...]) -> None: ...

    def assert_accepting_jobs(self) -> None: ...

    async def drain_preparations(
        self, session_ids: list[str] | None = None, *, thread_id: str | None = None,
    ) -> None: ...

    async def shutdown(self) -> None: ...

    def reserve_user_execution_identity(self) -> TurnExecutionIdentity: ...

    def reserve_internal_job_id(self) -> str: ...

    async def list(self, session_id: str | None = None) -> list[JobDTO]: ...

    async def get(self, job_id: str) -> JobDTO: ...

    def active_execution_input(self, admission: ExecutionAdmission, gateway_id: str) -> str | tuple[str, str] | None: ...

    def is_persistent_task_root(self, job_id: str) -> bool: ...


    def active_thread_execution_admission(self, session_id: str, thread_id: str) -> ExecutionAdmission | None: ...

    async def bind_thread_interrupt(
        self, session_id: str, thread_id: str, operation_id: str, *, policy: SessionStopPolicy,
    ) -> ThreadInterruptBinding: ...

    def accept_user_interrupt(self, admission: ExecutionAdmission, request_id: str) -> JobInterrupt: ...

    def has_session_preparation(self, session_id: str) -> bool: ...

    def thread_input_admission(
        self, session_id: str, thread_id: str, *, require_open_admission: bool = True,
    ) -> AbstractAsyncContextManager[None]: ...

    async def permits_idle_input(self, session_id: str, thread_id: str) -> bool: ...

    async def run_thread_idle_operation(
        self,
        session_id: str,
        thread_id: str,
        operation: Callable[[], Awaitable[T]],
    ) -> T: ...

    async def run_session_preparation(
        self,
        session_id: str,
        operation: Callable[[], Awaitable[T]],
        *,
        thread_id: str | None = None,
        require_open_admission: bool = True,
    ) -> T: ...

    async def run_session_control_operation(
        self,
        session_id: str,
        operation: Callable[[], Awaitable[T]],
        *,
        deadline: float | None,
        thread_id: str | None = None,
    ) -> T: ...

    def assert_session_control_open(self, session_id: str, thread_id: str | None = None) -> None: ...

    async def run_sessions_control_operation(
        self,
        session_ids: list[str],
        operation: Callable[[], Awaitable[T]],
        *,
        deadline: float,
    ) -> T: ...

    async def list_steps(self, job_id: str) -> list[StepDTO]: ...

    async def control(
        self,
        job_id: str,
        control_request: JobControlRequest,
        *, interrupt_request_id: str | None = None,
    ) -> JobControlResponseDTO: ...

    async def cancel_task_job(self, session_id: str, job_id: str) -> None: ...

    async def settle_task_job_cancellation(self, job_id: str) -> None: ...

    async def release_task_execution_pause(self, session_id: str, thread_id: str, execution_id: str) -> None: ...

    async def stop_session_jobs(
        self, session_id: str, *, thread_id: str | None = None,
        delete_records: bool = True, discard_pending: bool = True,
        pause_pending: bool = False, thread_deletion: bool = False,
    ) -> int: ...

    async def settle_jobs(self, job_ids: list[str]) -> None: ...

    async def list_pending(
        self, session_id: str, *, thread_id: str | None = None,
        after_commit: int | None = None, expected_revision: int | None = None,
    ) -> PendingRequestListDTO: ...

    async def list_pending_summaries(
        self,
        session_id: str,
        *,
        limit: int,
        thread_id: str,
    ) -> PendingRequestSummaryListDTO:
        """在调用方持有的 Session 读准入内查询；不建立写入或执行准入。"""
        ...

    async def reorder_pending(self, session_id: str, thread_id: str, *, message_ids: tuple[str, ...], expected_thread_revision: int) -> PendingRequestListDTO: ...

    async def remove_pending(
        self,
        session_id: str,
        message_id: str,
    ) -> PendingRequestListDTO: ...

    async def withdraw_pending(
        self, session_id: str, thread_id: str, *, message_ids: tuple[str, ...], for_edit: bool = False,
    ) -> PendingRequestWithdrawalDTO: ...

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
    ) -> JobDispatchSnapshotDTO: ...

    async def notify_execution_boundary(
        self,
        session_id: str,
        boundary: QueueDispatchBoundary,
        *,
        thread_id: str,
        execution_id: str,
    ) -> PendingRequestListDTO: ...
