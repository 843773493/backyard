"""同 Session initial intent 的真实 admission/bind/dispatch 编排。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Coroutine
from dataclasses import replace

from boxteam_plugin_sdk.request_context import (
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
from app.core.failures import bounded_failure_text
from app.core.job_event_bus import EventType
from app.core.key_lock_pool import KeyLockPool
from app.core.session_control_store import ThreadExecutionIntent
from app.core.session_control_store.contracts import ThreadSelection
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.prompting import PromptSection, internal_message_factory
from app.schemas.event import Event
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
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher

logger = logging.getLogger(__name__)


class ThreadInitialExecutionService:
    def __init__(self, *, factory: OwnerThreadCreationFactory, sessions: SessionService,
                 saver: RolloutCheckpointSaver, jobs: JobServiceProtocol,
                 dispatcher: RuntimeSourceDispatcher) -> None:
        self._factory = factory
        self._sessions = sessions
        self._saver = saver
        self._jobs = jobs
        self._dispatcher = dispatcher
        self._locks = KeyLockPool()
        self._tasks: set[asyncio.Task[None]] = set()
        self._error: BaseException | None = None
        self._closed = False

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

    async def bind_owner(self, session_id: str) -> None:
        async with self._locks.lock_for(session_id):
            async with self._sessions.session_write_admission(session_id):
                with self._factory.for_owner_session(session_id) as thread_owner:
                    control = thread_owner.control_store
                    worker = InitialExecutionBindingWorker(store=control, claim_owner="initial-execution", binder=self.binder)
                    worker.start()
                    try:
                        worker.bind_pending_once(eligible=self._can_bind)
                    finally:
                        worker.stop()
                    intents = control.list_initial_execution_intents()
            for intent in intents:
                # 归档时由停止操作结算 pending，临时关闭时保留原 intent 供恢复。
                if intent.initial_state == "idle" or intent.state != "bound":
                    continue
                target = InitialExecutionBindingTarget(intent=intent, execution_binding_id=intent.execution_binding_id, job_id=intent.job_id)
                outcome = self._saver.runtime_execution_outcome(session_id, intent.thread_id, intent.execution_binding_id)
                if outcome != "unknown":
                    await self._report(intent.session_id, intent.job_id)
                    continue
                binding, frozen, selection = self._binding(target)
                gateway_token = set_current_gateway_id(frozen.gateway_id)
                request_token = set_current_request_id(frozen.request_id)
                try:
                    await self._jobs.start_job(
                        session_id, frozen.message.content, thread_id=intent.thread_id,
                        execution_binding=binding,
                        message_id=f"seed-{intent.execution_binding_id}", message_created_at=intent.intent_created_at,
                        message_metadata={**frozen.message.metadata, "boxteam_model_plan_id": selection.model_plan_id},
                        agent_id=selection.agent_id,
                    )
                finally:
                    reset_current_request_id(request_token)
                    reset_current_gateway_id(gateway_token)

    async def start(self) -> None:
        _revision, nodes = self._sessions.path_resolver.catalog_store.read_nodes_snapshot(kind="session")
        for node in nodes:
            if node.state == "active":
                await self.bind_owner(node.node_id)

    async def on_event(self, event: Event) -> None:
        if event.type not in {EventType.JOB_COMPLETED, EventType.JOB_FAILED, EventType.JOB_CANCELLED} or self._closed:
            return
        payload = event.payload.model_dump()
        session_id = payload.get("session_id")
        if isinstance(session_id, str):
            self._spawn(self._report(session_id, event.job_id))

    def _spawn(self, coroutine: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self._error = task.exception()
            logger.error("child initial execution 回报失败", exc_info=(type(self._error), self._error, self._error.__traceback__))

    async def _report(self, session_id: str, job_id: str) -> None:
        with self._factory.for_owner_session(session_id) as thread_owner:
            control = thread_owner.control_store
            intent = control.find_initial_execution_intent_by_job_id(job_id)
            if intent is None or intent.initial_state != "running":
                return
            record = control.get_thread_creation_record(intent.creation_idempotency_key)
            frozen = frozen_thread_seed(record)
            if record.task_reference is None:
                raise RuntimeError("delegated child 缺少冻结 parent thread address")
            parent = json.loads(record.task_reference)
            outcome = self._saver.runtime_execution_outcome(session_id, intent.thread_id, intent.execution_binding_id)
            if outcome == "unknown":
                return
            content, provenance = self._saver.execution_output(session_id, intent.thread_id, intent.execution_binding_id)
            failure = (
                None if outcome in {"completed", "completed_empty"}
                else self._terminal_failure(session_id, intent.thread_id, intent.job_id)
            )
            message = internal_message_factory.build(
                kind="generated_session_result",
                control=(
                    "这是当前会话内 child thread 的执行结果。按任务结果继续处理；"
                    "outcome 为 failed 时 failure 给出失败原因，不得把空结果当作已完成。"
                ),
                sections=(PromptSection("control_context", {"outcome": outcome, "failure": failure}),
                          PromptSection("generated_session_result", content)),
                display_content=(
                    "委派任务已结束，正在处理返回结果。" if failure is None
                    else f"委派任务失败：{failure['message']}"
                ),
                display_provenance=replace(provenance, delegation_id=record.delegation_id),
            )
            gateway_token = set_current_gateway_id(frozen.gateway_id)
            request_token = set_current_request_id(frozen.request_id)
            try:
                await self._dispatcher.submit(
                    session_id, parent["parent_thread_id"], message,
                    source_id=f"subagent:{record.delegation_id}:result",
                    idempotency_key=f"subagent-result:{intent.admission_idempotency_key}",
                    task_trigger="follow_up",
                )
            finally:
                reset_current_request_id(request_token)
                reset_current_gateway_id(gateway_token)

    def _terminal_failure(self, session_id: str, thread_id: str, job_id: str) -> dict[str, str] | None:
        """子执行失败时读取原终态 failure，避免父线程只看到空结果、没有原因。"""
        try:
            admission = self._saver.execution_admission_for_job(
                session_id, thread_id=thread_id, job_id=job_id,
            )
            terminal = self._saver.execution_terminal_result(admission)
        except (KeyError, ValueError):
            # 准入尚未提交时不伪造原因；outcome 仍会如实告诉父线程执行失败。
            return None
        failure = None if terminal is None else terminal.failure
        if not isinstance(failure, dict):
            return None
        code, message = failure.get("code"), failure.get("message")
        if not isinstance(code, str) or not isinstance(message, str):
            return None
        return {
            "code": bounded_failure_text(code, max_bytes=128),
            "message": bounded_failure_text(message),
        }

    async def stop(self) -> None:
        self._closed = True
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        if self._error is not None:
            raise BaseExceptionGroup("child execution 回报失败", [self._error])
