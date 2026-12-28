"""会话停止编排：关闭准入、按策略排空；会话数据删除仍归删除 owner。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, closing
from typing import Literal, TypeVar

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.core.phase_observer import observe_phase
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_lifecycle_gate import OperationHolderGate
from app.domain.itemized.execution_queue import ExecutionQueuePause
from app.domain.session_stop import (
    ARCHIVE_SESSION_POLICY,
    DELETE_SESSION_POLICY,
    SessionStopPolicy,
)
from app.schemas.internal_v2.execution_control import (
    ThreadActivityControlRequest,
    ThreadControlRequest,
    ThreadExecutionControlDTO,
    ThreadInterruptReceiptDTO,
    ThreadResumeControlRequest,
)
from app.schemas.internal_v2.session import (
    SessionControlResultDTO,
    SessionInterruptResultDTO,
)
from app.services.business.session_interrupt_service import SessionInterruptService
from app.services.business.session_resources.registry import (
    SessionResourceProviderRegistry,
)
from app.services.business.session_service import SessionService

T = TypeVar("T")


class SessionStopService:
    def __init__(
        self, *, sessions: SessionService, jobs: JobServiceProtocol,
        interrupt: SessionInterruptService, resources: SessionResourceProviderRegistry,
        policy: Callable[[Literal["interrupt", "stop"]], SessionStopPolicy],
        drain_collaboration: Callable[[str, str | None, bool, bool], Awaitable[None]],
        pause_goal: Callable[[str, str | None], Awaitable[None]],
        close_runtime: Callable[[str, str | None], Awaitable[None]],
        holders: tuple[OperationHolderGate, ...],
        advancement_changed: Callable[[], None],
        pause_persistent_tasks: Callable[[str, str | None], Awaitable[None]],
        resume_execution: Callable[[ExecutionQueuePause], Awaitable[str]],
        clear_idle: Callable[[str, str | None, bool], None] | None = None,
    ) -> None:
        self._sessions = sessions
        self._jobs = jobs
        self._interrupt = interrupt
        self._resources = resources
        self._policy = policy
        self._drain_collaboration = drain_collaboration
        self._pause_goal = pause_goal
        self._close_runtime = close_runtime
        self._holders = holders
        self._advancement_changed = advancement_changed
        self._pause_persistent_tasks = pause_persistent_tasks
        self._resume_execution = resume_execution
        self._clear_idle = clear_idle

    async def execution_control_snapshot(self, session_id: str, thread_id: str) -> ThreadExecutionControlDTO:
        async with self._sessions.session_read_admission(session_id):
            await self._sessions.resolve_thread(session_id, thread_id)
            return await self._jobs.thread_control_snapshot(session_id, thread_id)

    async def control_execution(
        self, session_id: str, thread_id: str, payload: ThreadControlRequest,
    ) -> ThreadExecutionControlDTO:
        # 身份校验不唤醒 runtime；推进门与执行领取由 Job 调度锁保护。
        async with self._sessions.session_read_admission(session_id):
            await self._sessions.resolve_thread(session_id, thread_id)
        if payload.action in {"pause", "resume"}:
            async with self._jobs.thread_input_admission(session_id, thread_id):
                result = await self._jobs.control_thread_advancement(
                    session_id, thread_id, action=payload.action,
                    expected_execution_id=payload.expected_execution_id if isinstance(payload, ThreadResumeControlRequest) else None,
                    expected_pause_id=payload.expected_pause_id if isinstance(payload, ThreadResumeControlRequest) else None,
                    operation_id=payload.operation_id if isinstance(payload, ThreadActivityControlRequest) else None,
                    resume_execution=self._resume_execution,
                )
            self._advancement_changed()
            return result
        if isinstance(payload, ThreadActivityControlRequest):
            receipt = await self._interrupt_current_thread(session_id, thread_id, payload.operation_id)
            self._advancement_changed()
            snapshot = await self.execution_control_snapshot(session_id, thread_id)
            return snapshot.model_copy(update={"interrupt_receipt": receipt})
        await self.stop(session_id, expected=(thread_id, payload.expected_execution_id), preserve_pending=True)
        self._advancement_changed()
        return await self.execution_control_snapshot(session_id, thread_id)

    async def _interrupt_current_thread(
        self, session_id: str, thread_id: str, operation_id: str,
    ) -> ThreadInterruptReceiptDTO:
        continue_execution: str | None = None

        async def run() -> ThreadInterruptReceiptDTO:
            nonlocal continue_execution
            async with self._sessions.session_write_admission(session_id):
                self._sessions.assert_stop_scope_open(session_id, thread_id)
            binding = await self._jobs.bind_thread_interrupt(
                session_id, thread_id, operation_id,
                policy=self._policy("interrupt").model_copy(update={"scope": "thread", "collaboration": "keep"}),
            )
            execution_id = binding.execution_id
            receipt = ThreadInterruptReceiptDTO(operation_id=operation_id, execution_id=execution_id)
            if execution_id is None:
                return receipt
            try:
                result = await self._interrupt.interrupt(
                    session_id, thread_id=thread_id, execution_id=execution_id,
                    interrupt_request_id=f"intr_{operation_id}",
                )
            except ClientStateConflictError:
                current = self._jobs.active_thread_execution_admission(session_id, thread_id)
                if current is not None and current.execution_id == execution_id:
                    raise
                return receipt
            if result.status in {"cancelling", "cancelled"}:
                await self._settle_work(session_id, thread_id, binding.policy)
                if binding.policy.pending_messages == "continue":
                    continue_execution = execution_id
            return receipt

        receipt = await self._run_control(session_id, thread_id, run)
        if continue_execution is not None:
            await self._jobs.notify_execution_boundary(
                session_id, "execution_interrupted", thread_id=thread_id, execution_id=continue_execution,
            )
        return receipt

    async def _check_expected(self, session_id: str, expected: tuple[str, str | None] | None) -> None:
        if expected is not None:
            snapshot = await self._jobs.thread_control_snapshot(session_id, expected[0])
            if snapshot.execution_id != expected[1]:
                raise ValueError("执行已变化，请刷新控制状态后重试")

    async def interrupt(
        self, session_id: str, *, thread_id: str | None = None,
        execution_id: str | None = None,
    ) -> SessionInterruptResultDTO:
        target = thread_id or await self._sessions.resolve_main_thread(session_id)
        if execution_id is not None:
            async with self._jobs.thread_input_admission(session_id, target):
                async with self._sessions.session_write_admission(session_id):
                    self._sessions.assert_new_work(session_id, target)
                return await self._interrupt.interrupt(session_id, thread_id=target, execution_id=execution_id)
        policy = self._policy("interrupt")
        target_thread = target if policy.scope == "thread" else None

        async def run() -> SessionInterruptResultDTO:
            async with self._sessions.session_write_admission(session_id):
                self._sessions.assert_stop_scope_open(session_id, target_thread)
            result = await self._interrupt.interrupt(
                session_id, thread_id=target,
            )
            # 自然完成已经赢得终态裁决；不能再取消尚在发布完成镜像的原 Job。
            if result.status == "completed":
                return result
            await self._settle_work(session_id, target_thread, policy)
            return result

        result = await self._run_control(session_id, target_thread, run)
        if policy.pending_messages == "continue" and result.status in {"cancelling", "cancelled"}:
            await self._jobs.notify_execution_boundary(
                session_id, "execution_interrupted", thread_id=result.thread_id, execution_id=result.execution_id,
            )
        return result

    async def stop(
        self, session_id: str, *, expected: tuple[str, str | None] | None = None,
        preserve_pending: bool = False,
    ) -> SessionControlResultDTO:
        policy = self._policy("stop")
        if preserve_pending:
            # Composer 的完全打断覆盖整个会话，但不隐含删除用户的排队输入。
            policy = policy.model_copy(update={"scope": "session", "jobs": "cancel", "pending_messages": "keep"})
        async with self._sessions.session_read_admission(session_id):
            await self._sessions.get(session_id)
            target_thread = (
                await self._sessions.resolve_main_thread(session_id)
                if policy.scope == "thread" else None
            )

        async def run() -> SessionControlResultDTO:
            await self._check_expected(session_id, expected)
            async with self._sessions.session_write_admission(session_id):
                self._sessions.assert_stop_scope_open(session_id, target_thread)
            await self._pause_persistent_tasks(session_id, target_thread)
            await self._settle_work(session_id, target_thread, policy)
            if self._clear_idle is not None:
                self._clear_idle(session_id, target_thread, False)
            return SessionControlResultDTO(session_id=session_id, action="stop", status="stopped")

        return await self._run_control(session_id, target_thread, run)

    async def stop_for_archive(self, session_id: str, thread_id: str | None) -> None:
        # 目录 owner 管理收尾提示及恢复，等待者超时不能取消正在结算的 Job。
        async def stop() -> None:
            await observe_phase(thread_id or session_id, "archive.stop.admitted", details={"session_id": session_id})
            await self._pause_persistent_tasks(session_id, thread_id)
            # 归档范围由目录操作指定，全部参与者按这个精确范围结算。
            await self._settle_work(session_id, thread_id, ARCHIVE_SESSION_POLICY, archiving=True)
            if self._clear_idle is not None:
                self._clear_idle(session_id, thread_id, False)

        await self._jobs.run_session_control_operation(session_id, stop, thread_id=thread_id, deadline=None)

    async def _settle_work(
        self, session_id: str, thread_id: str | None, policy: SessionStopPolicy, *, archiving: bool = False,
    ) -> None:
        if policy.goal == "pause":
            await self._pause_goal(session_id, thread_id)
        await self._jobs.stop_session_jobs(
            session_id, thread_id=thread_id,
            delete_records=policy.jobs == "delete",
            discard_pending=policy.pending_messages == "discard",
            pause_pending=policy.pending_messages == "keep",
        )
        await self._drain_active_resources(session_id, policy, thread_id, archiving=archiving)

    async def _run_control(self, session_id: str, thread_id: str | None, operation: Callable[[], Awaitable[T]]) -> T:
        deadline = asyncio.get_running_loop().time() + 30
        async with asyncio.timeout_at(deadline):
            return await self._jobs.run_session_control_operation(
                session_id, operation, thread_id=thread_id, deadline=deadline,
            )

    async def drain_for_deletion(self, session_id: str) -> None:
        """删除 owner 已关闭准入并取得原 holder/gate；不重复取锁或删除历史。"""
        await self._sessions.get(session_id)
        await self._jobs.stop_session_jobs(session_id)
        if self._clear_idle is not None:
            self._clear_idle(session_id, None, True)
        await self._drain_resources(session_id, DELETE_SESSION_POLICY, None)

    async def drain_thread_for_deletion(self, session_id: str, thread_id: str) -> None:
        # 目录已拒绝新写入。父删除可能已持有整 Session 的 Job 控制范围，只等待原准备归还。
        await self._jobs.drain_preparations([session_id], thread_id=thread_id)
        async with self._sessions.session_deletion_settlement(session_id):
            path = self._sessions.path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME
            with closing(SessionControlStore(path)) as control:
                control.cancel_pending_initial_executions(thread_id)
        await self._pause_persistent_tasks(session_id, thread_id)
        await self._jobs.stop_session_jobs(session_id, thread_id=thread_id, thread_deletion=True)
        if self._clear_idle is not None:
            self._clear_idle(session_id, thread_id, True)
        await self._drain_active_resources(session_id, DELETE_SESSION_POLICY, thread_id)
        await self._sessions.settle_thread_creations(session_id, thread_id, reason="thread_deleted")

    async def _drain_active_resources(
        self, session_id: str, policy: SessionStopPolicy, thread_id: str | None, *, archiving: bool = False,
    ) -> None:
        if not policy.requires_resource_drain:
            return
        # Job owner 已关闭新准入；排空等待必须让原操作取得自己的发布/结算 gate。
        async with AsyncExitStack() as scope:
            for holder in self._holders:
                await scope.enter_async_context(holder.lock_for(session_id))
            await self._drain_resources(session_id, policy, thread_id, archiving=archiving)

    async def _drain_resources(
        self, session_id: str, policy: SessionStopPolicy, thread_id: str | None, *, archiving: bool = False,
    ) -> None:
        await self._resources.cleanup_session(session_id, policy=policy, thread_id=thread_id)
        if policy.collaboration == "stop":
            await self._drain_collaboration(session_id, thread_id, archiving, policy is DELETE_SESSION_POLICY)
        if policy.thread_runtime == "close":
            await self._close_runtime(session_id, thread_id)
