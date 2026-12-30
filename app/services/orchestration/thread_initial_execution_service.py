"""同 Session initial intent 的真实 admission/bind/dispatch 编排。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from langchain_core.messages import HumanMessage

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.key_lock_pool import KeyLockPool
from app.core.session_control_store import SessionControlStore, ThreadExecutionIntent
from app.core.session_control_store.contracts import ThreadSelection
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.services.business.session_service import SessionService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.mapping.itemized.thread_seed import (
    FrozenThreadSeed,
    frozen_thread_seed,
)
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBinder,
    InitialExecutionBindingTarget,
    InitialExecutionBindingWorker,
    InitialExecutionBindOutcome,
)
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)

if TYPE_CHECKING:
    from app.services.orchestration.thread_recovery import ThreadRecovery


class ThreadInitialExecutionService:
    def __init__(self, *, factory: OwnerThreadCreationFactory, sessions: SessionService,
                 saver: RolloutCheckpointSaver, jobs: JobServiceProtocol,
                 settle_terminal: Callable[[ThreadExecutionIntent, str], Awaitable[None]],
                 delegated_work_pending: Callable[[SessionControlStore, ThreadExecutionIntent, str], bool],
                 recovery: ThreadRecovery) -> None:
        self._factory = factory
        self._sessions = sessions
        self._saver = saver
        self._jobs = jobs
        self._settle_terminal = settle_terminal
        self._delegated_work_pending = delegated_work_pending
        self._recovery = recovery
        self._locks = KeyLockPool()

    @property
    def binder(self) -> InitialExecutionBinder:
        return self._bind

    def _binding(self, target: InitialExecutionBindingTarget) -> tuple[TurnExecutionIdentity, FrozenThreadSeed, ThreadSelection]:
        intent = target.intent
        if (target.execution_binding_id, target.job_id) != (intent.execution_binding_id, intent.job_id):
            raise RuntimeError("initial execution binder target 与冻结 identity 不一致")
        with self._factory.for_owner_session(intent.session_id) as thread_owner:
            control = thread_owner.control_store
            control.validate_initial_execution_readiness(intent)
            record = control.get_thread_creation_record(intent.creation_idempotency_key)
            frozen = frozen_thread_seed(record)
            binding = TurnExecutionIdentity(
                job_id=intent.job_id, turn_id=f"turn-{intent.execution_binding_id}",
                admission_idempotency_key=intent.admission_idempotency_key,
            )
            return binding, frozen, ThreadSelection(record.initial_agent_id, record.initial_model_plan_id)

    def _bind(self, target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
        binding, frozen, selection = self._binding(target)
        intent = target.intent
        message_id = f"seed-{intent.execution_binding_id}"
        queue_input = ExecutionQueueInput(
            execution_binding=binding, message_id=message_id,
            agent_id=selection.agent_id, model_plan_id=selection.model_plan_id,
            queue_dispatch_policy="after_execution", gateway_id=frozen.gateway_id,
            request_id=frozen.request_id, created_at=intent.intent_created_at,
        )
        self._saver.accept_seed_turn(
            intent.session_id, thread_id=intent.thread_id, execution_id=intent.execution_binding_id,
            queue_input=queue_input, reference=frozen.reference,
            message=HumanMessage(
                id=message_id, content=frozen.message.content,
                response_metadata={**frozen.message.metadata, "message_id": message_id, "created_at": intent.intent_created_at},
            ),
        )
        return InitialExecutionBindOutcome(execution_binding_id=intent.execution_binding_id, job_id=intent.job_id)

    def _can_bind(self, intent: ThreadExecutionIntent) -> bool:
        try:
            self._sessions.assert_new_work(intent.session_id, intent.thread_id)
        except SessionArchiveConflictError:
            return False
        # Worker 持 Session 写准入，同步完成 eligibility、claim 和 seed 提交。
        try:
            self._jobs.assert_session_control_open(intent.session_id, intent.thread_id)
        except SessionDeletionPendingError:
            return False
        return True

    def has_pending_work(self, session_id: str, thread_id: str) -> bool:
        """只查精确 Thread 的 intent/outcome，并统一核对其委派回报义务。"""
        with self._factory.for_owner_session(session_id, read_only=True) as thread_owner:
            control = thread_owner.control_store
            intent = control.find_initial_execution_intent_by_thread_id(thread_id)
            if intent is None or intent.initial_state == "idle" or intent.state == "cancelled":
                return False
            if intent.state == "pending":
                return True
            if intent.state != "bound":
                return False
            outcome = self._saver.runtime_execution_outcome(session_id, thread_id, intent.execution_binding_id)
            return (
                outcome == "unknown"
                or self._delegated_work_pending(control, intent, outcome)
            )

    async def recover_thread(self, session_id: str, thread_id: str) -> None:
        """恢复一个 child Thread 的初始执行，不枚举同 Session 其它意图。"""
        async with self._locks.lock_for(f"{session_id}/{thread_id}"):
            async with self._sessions.session_write_admission(session_id):
                with self._factory.for_owner_session(session_id) as thread_owner:
                    control = thread_owner.control_store
                    intent = control.find_initial_execution_intent_by_thread_id(thread_id)
                    if intent is None or intent.initial_state == "idle" or intent.state == "cancelled":
                        return
                    if intent.state == "pending":
                        if not self._can_bind(intent):
                            return
                        worker = InitialExecutionBindingWorker(
                            store=control, claim_owner="initial-execution", binder=self.binder,
                        )
                        worker.start()
                        try:
                            worker.bind_one(intent)
                        finally:
                            worker.stop()
                        intent = control.find_initial_execution_intent_by_thread_id(thread_id)
                        if intent is None:
                            raise RuntimeError("绑定初始执行后 intent 消失")
            # 归档时由停止操作结算 pending，临时关闭时保留原 intent 供恢复。
            if intent.state != "bound":
                return
            outcome = self._saver.runtime_execution_outcome(session_id, thread_id, intent.execution_binding_id)
            if outcome != "unknown":
                await self._settle_terminal(intent, outcome)
                return
            if not self._saver.thread_has_pending_execution_work(session_id, thread_id):
                raise RuntimeError(
                    "bound initial execution 缺少可恢复队列且没有可读终态；保留恢复候选: "
                    f"session_id={session_id}, thread_id={thread_id}, "
                    f"execution_id={intent.execution_binding_id}"
                )
            target = InitialExecutionBindingTarget(
                intent=intent, execution_binding_id=intent.execution_binding_id, job_id=intent.job_id,
            )
            binding, frozen, selection = self._binding(target)
            gateway_token = set_current_gateway_id(frozen.gateway_id)
            request_token = set_current_request_id(frozen.request_id)
            try:
                await self._jobs.start_job(
                    session_id, frozen.message.content, thread_id=thread_id,
                    execution_binding=binding,
                    message_id=f"seed-{intent.execution_binding_id}", message_created_at=intent.intent_created_at,
                    message_metadata={**frozen.message.metadata, "backyard_model_plan_id": selection.model_plan_id},
                    agent_id=selection.agent_id,
                )
            finally:
                reset_current_request_id(request_token)
                reset_current_gateway_id(gateway_token)
            self._recovery.changed(session_id, thread_id)
