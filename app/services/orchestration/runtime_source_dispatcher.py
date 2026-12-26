"""runtime producer 的生命周期准入与持久 wakeup 消费。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import asdict
from typing import Literal, cast

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.request_context import (
    get_current_request_id,
    reset_current_request_id,
    set_current_request_id,
)
from langchain_core.messages import HumanMessage

from app.abstractions.internal_message import (
    PreparedInternalMessage,
    RuntimeContextMode,
    RuntimeContextReceipt,
)
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.execution_identity import (
    get_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.failures import failure_detail
from app.core.key_lock_pool import KeyLockPool
from app.core.phase_observer import observe_phase
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_control_store.contracts import ThreadSelection
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import (
    InternalExecutionIntent,
    TaskTrigger,
)
from app.domain.itemized.execution_queue import (
    ComposerAdmissionDelivery,
    ComposerQueueReceipt,
    DispatchPrerequisite,
    ExecutionQueuePause,
    ExecutionQueueRecord,
    MessageSubmissionConflictError,
)
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.runtime_wakeup import (
    RuntimeExecutionWakeup,
    runtime_source_operation_digest,
)
from app.prompting import PromptSection, internal_message_factory
from app.prompting.validation import validate_internal_message
from app.schemas.internal_v2.job import JobDispatchSnapshotDTO, JobDispatchStatus
from app.schemas.internal_v2.message import MessageRunAccepted
from app.schemas.internal_v2.pending_request import QueueDispatchPolicy
from app.services.business.session_service import SessionService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.runtime_state import (
    runtime_context_decision,
)

_CONTEXT_RECOVERY_REF = "runtime-context:v1:"
_WAKEUP_RECOVERY_REF = "runtime-wakeup:"


def background_result_identity(session_id: str, thread_id: str, idempotency_key: str) -> tuple[str, str]:
    digest = runtime_source_operation_digest(session_id, thread_id, idempotency_key)
    return f"result:{digest}", f"rmsg_{digest}"


class RuntimeSourceDispatcher:
    def __init__(
        self, *, saver: RolloutCheckpointSaver,
        session_service: SessionService, job_service: JobServiceProtocol,
        restore_wakeup: Callable[[ExecutionQueueRecord], bool] | None = None,
    ) -> None:
        self._saver = saver
        self._sessions = session_service
        self._jobs = job_service
        self._dispatch_locks = KeyLockPool()
        self._restore_wakeup = restore_wakeup

    async def submit_background_result(
        self, session_id: str, thread_id: str, message: PreparedInternalMessage, *,
        source_id: str, idempotency_key: str, batch: str, source_execution_id: str | None,
        expected_agent_id: str | None = None, authorize: Callable[[], None] | None = None,
        required_catalog_member: tuple[str, str] | None = None,
        required_source_revision: tuple[str, str, int] | None = None,
        delivery: Literal["start_or_steer_turn", "queue"] = "start_or_steer_turn",
    ) -> ComposerQueueReceipt:
        """与普通待发共用队列和封存事务。入队不分配 Turn，也不打断原请求。"""
        validate_internal_message(message.content, message.metadata)
        operation_id, message_id = background_result_identity(session_id, thread_id, idempotency_key)
        submission_hash = sha256_jcs({
            "source_id": source_id, "batch": batch, "source_execution_id": source_execution_id,
            "content": message.content, "metadata": message.metadata,
            **({"delivery": delivery} if delivery == "queue" else {}),
            **({"required_catalog_member": required_catalog_member} if required_catalog_member is not None else {}),
            **({"required_source_revision": required_source_revision} if required_source_revision is not None else {}),
        })
        async with self._jobs.thread_input_admission(session_id, thread_id, require_open_admission=False):
            receipt = self._saver.composer_queue_receipt(session_id, thread_id, operation_id)
            created = receipt is None
            if receipt is None:
                selection = await self._sessions.resolve_thread_input_selection(
                    session_id, thread_id, expected_agent_id=expected_agent_id,
                )
                async with self._sessions.session_write_admission(session_id, thread_id=thread_id):
                    self._sessions.assert_new_work(session_id, thread_id)
                    self._jobs.assert_session_control_open(session_id, thread_id)
                    if authorize is not None:
                        authorize()
                    receipt = self._saver.enqueue_background_result(
                        session_id, thread_id, operation_id=operation_id, message_id=message_id,
                        message=message, submission_hash=submission_hash, source_id=source_id,
                        batch=batch, source_execution_id=source_execution_id,
                        agent_id=selection.agent_id, model_plan_id=selection.model_plan_id,
                        gateway_id=get_current_gateway_id(), request_id=get_current_request_id(),
                        required_catalog_member=required_catalog_member,
                        required_source_revision=required_source_revision,
                        delivery=delivery,
                    )
            elif receipt.submission_hash != submission_hash:
                raise MessageSubmissionConflictError("后台结果身份与其原提交不一致")
        if created:
            await observe_phase(operation_id, "background_result.committed", details={
                "session_id": session_id, "thread_id": thread_id,
                "received_commit_id": receipt.received_commit_id, "request_id": get_current_request_id(),
            })
        if receipt.disposition in {"queued", "pending_steering"}:
            await self._jobs.dispatch_composer_input(session_id, thread_id)
        return receipt

    def background_result_receipt(
        self, session_id: str, thread_id: str, *, idempotency_key: str,
    ) -> ComposerQueueReceipt | None:
        operation_id, _ = background_result_identity(session_id, thread_id, idempotency_key)
        return self._saver.composer_queue_receipt(session_id, thread_id, operation_id)

    async def recover_background_result(
        self, session_id: str, thread_id: str, *, idempotency_key: str,
    ) -> bool:
        receipt = self.background_result_receipt(session_id, thread_id, idempotency_key=idempotency_key)
        if receipt is None:
            return False
        if receipt.disposition in {"queued", "pending_steering"}:
            await self._jobs.dispatch_composer_input(session_id, thread_id)
        return True

    async def submit_source_input(
        self, session_id: str, thread_id: str, message: PreparedInternalMessage, *, source_id: str,
        source: Literal["collaboration", "persistent_task"], operation_id: str, message_id: str,
        submission_hash: str, delivery: ComposerAdmissionDelivery,
        authorize: Callable[[], None] | None = None,
    ) -> ComposerQueueReceipt:
        """幂等受理 Thread 输入，释放写准入后通知调度，并返回同一操作的回执。"""
        validate_internal_message(message.content, message.metadata)

        accepted: ComposerQueueReceipt | None = None
        try:
            async with self._jobs.thread_input_admission(session_id, thread_id, require_open_admission=False):
                receipt = await run_sync_shielded(self._saver.composer_queue_receipt, session_id, thread_id, operation_id)
                first_received = receipt is None
                if receipt is not None:
                    if receipt.submission_hash != submission_hash:
                        raise MessageSubmissionConflictError("来源操作身份与原接收不一致")
                    accepted = receipt
                else:
                    selection = await self._sessions.resolve_thread_input_selection(session_id, thread_id)
                    async with self._sessions.session_write_admission(session_id, thread_id=thread_id):
                        self._sessions.assert_new_work(session_id, thread_id)
                        self._jobs.assert_session_control_open(session_id, thread_id)
                        if authorize is not None:
                            authorize()

                        def persist() -> None:
                            nonlocal accepted
                            accepted = self._saver.enqueue_source_input(
                                session_id, thread_id, operation_id=operation_id, message_id=message_id,
                                message=message, submission_hash=submission_hash, source_id=source_id,
                                agent_id=selection.agent_id, model_plan_id=selection.model_plan_id,
                                gateway_id=get_current_gateway_id(), request_id=get_current_request_id(),
                                delivery=delivery, source=source,
                            )

                        await run_sync_shielded(persist)
            if source == "collaboration" and first_received:
                await observe_phase(source_id, "communication.inbox.input_received")
        except asyncio.CancelledError:
            if accepted is not None and accepted.disposition in {"queued", "pending_steering"}:
                # 同步写已提交时，即使调用方取消也须在写准入释放后交给调度。
                await run_cleanup_shielded(lambda: self._jobs.dispatch_composer_input(session_id, thread_id))
            raise
        assert accepted is not None
        return await self._dispatch_source_input(session_id, thread_id, accepted)

    async def recover_source_input(
        self, session_id: str, thread_id: str, *, operation_id: str,
    ) -> ComposerQueueReceipt | None:
        """恢复已受理的输入；原正文和当前授权仅在首次提交时使用。"""
        receipt = await run_sync_shielded(self._saver.composer_queue_receipt, session_id, thread_id, operation_id)
        if receipt is None:
            return None
        return await self._dispatch_source_input(session_id, thread_id, receipt)

    async def _dispatch_source_input(
        self, session_id: str, thread_id: str, receipt: ComposerQueueReceipt,
    ) -> ComposerQueueReceipt:
        if receipt.disposition in {"queued", "pending_steering"}:
            await self._jobs.dispatch_composer_input(session_id, thread_id)
            current = await run_sync_shielded(
                self._saver.composer_queue_receipt, session_id, thread_id, receipt.operation_id,
            )
            if current is not None:
                return current
        return receipt

    async def resume_execution(self, pause: ExecutionQueuePause) -> str:
        """原暂停身份提供幂等键；新执行沿现有 source 准入，不重放旧工具节点。"""
        if pause.execution_id is None or pause.outcome != "execution_lost":
            raise ValueError("只有进程退出后丢失的暂停执行需要创建后续执行")
        admission = self._saver.execution_admission(
            pause.session_id, thread_id=pause.thread_id, execution_id=pause.execution_id,
        )
        message = internal_message_factory.build(
            kind="execution_resume",
            control="用户要求继续进程退出前暂停的任务。基于已保存上下文继续推进；"
                    "未确认结果的工具可能已产生副作用，先核实实际状态，不要盲目重复执行。",
            sections=(PromptSection("control_context", {"previous_execution_id": pause.execution_id}),),
        )
        if admission.turn_id is not None:
            digest = runtime_source_operation_digest(pause.session_id, pause.thread_id, pause.pause_id)
            job_id = f"rjob_{digest}"
            notice = runtime_context_decision(
                pause.session_id, pause.thread_id, message, source_id="execution_resume",
                item_id=f"item-resume-{digest}", context_mode="event",
            )
            async with self._sessions.session_write_admission(pause.session_id, thread_id=pause.thread_id):
                self._saver.resume_turn(
                    pause.session_id, thread_id=pause.thread_id, turn_id=admission.turn_id, job_id=job_id,
                    pause_id=pause.pause_id, expected_execution_id=pause.execution_id, resume_notice=notice,
                )
            return job_id
        original = self._saver.execution_queue_record(pause.session_id, pause.thread_id, admission.job_id).input
        accepted = await self.submit(
            pause.session_id, pause.thread_id, message, source_id=f"execution_resume:{pause.execution_id}",
            idempotency_key=f"execution-resume:{pause.pause_id}",
            continuation_selection=ThreadSelection(original.agent_id, original.model_plan_id),
            task_trigger="follow_up",
        )
        return accepted.job_id

    def submitted(
        self, session_id: str, thread_id: str, *, idempotency_key: str,
    ) -> RuntimeExecutionWakeup | None:
        """区分已提交的准入恢复与尚未发生的新准入，不以邮箱事实代替。"""
        digest = runtime_source_operation_digest(session_id, thread_id, idempotency_key)
        return self._saver.runtime_wakeup_for_admission(session_id, thread_id, f"radm_{digest}")

    async def recover_submission(
        self, session_id: str, thread_id: str, *, source_id: str, idempotency_key: str,
    ) -> bool:
        """可信生产者凭已冻结身份恢复投递，不重新解释原提交正文。"""
        wakeup = self.submitted(session_id, thread_id, idempotency_key=idempotency_key)
        if wakeup is None:
            return False
        if wakeup.source_id != source_id:
            raise RuntimeError("runtime wakeup 已提交的来源与恢复身份不一致")
        if not self._saver.runtime_wakeup_dispatch_settled(wakeup):
            await self.dispatch(wakeup)
        return True

    def context_published(
        self, session_id: str, thread_id: str, message: PreparedInternalMessage,
        *, source_id: str, idempotency_key: str,
        context_mode: RuntimeContextMode = "event",
    ) -> RuntimeContextReceipt | None:
        """只查询原发布事实；任务暂停、编辑或重启后也不能丢失已提交回执。"""
        digest = runtime_source_operation_digest(session_id, thread_id, idempotency_key)
        item_id = f"item-rstate_{digest}" if context_mode == "state" else f"item-rmsg_{digest}"
        published = self._saver.runtime_context_publication(session_id, thread_id, item_id, context_mode=context_mode)
        if published is None:
            return None
        preimage, revision = published
        expected = sha256_jcs({
            "session_id": session_id, "thread_id": thread_id,
            "source_id": source_id, "prompt": message.content,
            "metadata": message.metadata, "delivery_mode": "context_only",
            **({"context_mode": "state"} if context_mode == "state" else {}),
        }).rsplit(":", 1)[1]
        if preimage != expected:
            raise RuntimeError("runtime context 已提交正文与查询 preimage 冲突")
        return RuntimeContextReceipt(session_id, thread_id, source_id, item_id, revision)

    async def publish_context(
        self, session_id: str, thread_id: str, message: PreparedInternalMessage,
        *, source_id: str, idempotency_key: str,
        context_mode: RuntimeContextMode = "event",
    ) -> RuntimeContextReceipt:
        """仅发布事件或状态，沿唯一source owner入库，不分配执行。"""
        validate_internal_message(message.content, message.metadata)
        digest = runtime_source_operation_digest(session_id, thread_id, idempotency_key)
        item_id = f"item-rstate_{digest}" if context_mode == "state" else f"item-rmsg_{digest}"
        decision = runtime_context_decision(
            session_id, thread_id, message, source_id=source_id, item_id=item_id, context_mode=context_mode,
        )
        async with self._sessions.session_write_admission(session_id):
            replay = self.context_published(
                session_id, thread_id, message, source_id=source_id,
                idempotency_key=idempotency_key, context_mode=context_mode,
            )
            if replay is None:
                self._sessions.assert_new_work(session_id, thread_id)
            resolver = self._sessions.path_resolver
            resolver.resolve_thread_node(session_id, thread_id)
            with closing(SessionControlStore(
                resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME,
            )) as control:
                if replay is not None:
                    prior = control.find_lease_by_operation(f"radm_{digest}")
                    if prior is not None and prior.state == "settling":
                        control.settle_lease(
                            lease_id=prior.lease_id, expected_fencing_token=prior.fencing_token,
                            outcome="completed",
                        )
                    return replay
                lease = control.create_or_get_lease(
                    operation_kind="context_control", operation_identity=f"radm_{digest}",
                    preimage_hash=sha256_jcs({
                        "session_id": session_id, "thread_id": thread_id,
                        "source_id": source_id, "prompt": message.content,
                        "metadata": message.metadata, "delivery_mode": "context_only",
                        **({"context_mode": "state"} if context_mode == "state" else {}),
                    }).rsplit(":", 1)[1], recovery_ref=_CONTEXT_RECOVERY_REF + canonical_json_bytes({
                        "thread_id": thread_id, "item_id": item_id,
                        **({"context_mode": "state"} if context_mode == "state" else {}),
                    }).decode(),
                )
                if lease.state == "active":
                    lease = control.mark_lease_settling(
                        lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                    )
                if lease.state not in {"settling", "completed"}:
                    raise RuntimeError("runtime context 的生命周期准入已失效")
                self._saver.consume_mutation_intent(decision)
                if lease.state == "settling":
                    control.settle_lease(
                        lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                        outcome="completed",
                    )
        receipt = self.context_published(session_id, thread_id, message, source_id=source_id,
                                         idempotency_key=idempotency_key, context_mode=context_mode)
        if receipt is None:
            raise RuntimeError("runtime context发布后缺少canonical回执")
        return receipt

    def recover_context_publications(self, session_id: str) -> int:
        """调用方持 Session exclusive；按具名恢复引用核对原提交，不重放正文。"""
        resolver = self._sessions.path_resolver
        count = 0
        with closing(SessionControlStore(resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME)) as control:
            for lease in control.list_non_terminal_leases():
                if lease.operation_kind != "context_control" or lease.recovery_ref is None or not lease.recovery_ref.startswith(_CONTEXT_RECOVERY_REF):
                    continue
                reference = json.loads(lease.recovery_ref.removeprefix(_CONTEXT_RECOVERY_REF))
                if not isinstance(reference, dict) or reference.keys() not in ({"thread_id", "item_id"}, {"thread_id", "item_id", "context_mode"}):
                    raise ValueError("runtime context 恢复引用结构非法")
                thread_id, item_id = reference["thread_id"], reference["item_id"]
                if not isinstance(thread_id, str) or not isinstance(item_id, str):
                    raise TypeError("runtime context 恢复引用必须明确 Thread 和 item")
                resolver.resolve_thread_node(session_id, thread_id)
                context_mode = reference.get("context_mode", "event")
                if context_mode not in {"event", "state"}:
                    raise ValueError("runtime context 恢复模式非法")
                published = self._saver.runtime_context_publication(session_id, thread_id, item_id, context_mode=context_mode)
                preimage = None if published is None else published[0]
                if preimage is not None and preimage != lease.preimage_hash:
                    raise RuntimeError("runtime context 已提交正文与原准入 preimage 不一致")
                lease = control.takeover_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token)
                lease = control.mark_lease_settling(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token)
                control.settle_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                                    outcome="completed" if preimage is not None else "failed")
                count += 1
        return count

    async def submit(
        self, session_id: str, thread_id: str, message: PreparedInternalMessage,
        *, source_id: str, idempotency_key: str,
        queue_dispatch_policy: QueueDispatchPolicy = "after_execution",
        context_mode: RuntimeContextMode = "event",
        background: bool = False,
        expected_agent_id: str | None = None,
        continuation_selection: ThreadSelection | None = None,
        task_trigger: TaskTrigger,
        dispatch_prerequisite: DispatchPrerequisite | None = None,
        state_dispatch_metadata: Mapping[str, object] | None = None,
        authorize: Callable[[], None] | None = None,
    ) -> MessageRunAccepted:
        validate_internal_message(message.content, message.metadata)
        state_message = message if context_mode == "state" else None
        if state_message is not None:
            message = internal_message_factory.build(
                kind="runtime_state_changed", control="按来源最新状态处理本次执行请求；状态正文由上下文来源提供。",
                sections=(PromptSection("control_context", {
                    "source_id": source_id,
                    "content_revision": sha256_jcs({"content": state_message.content, "metadata": state_message.metadata}),
                }),), metadata={"source": "runtime_state", **(state_dispatch_metadata or {})},
            )
        digest = runtime_source_operation_digest(session_id, thread_id, idempotency_key)
        intent = InternalExecutionIntent(
            message_id=f"rmsg_{digest}", execution_id=f"rexec_{digest}",
            admission_idempotency_key=f"radm_{digest}",
        )
        async with (
            self._jobs.thread_input_admission(session_id, thread_id, require_open_admission=False),
            self._dispatch_locks.lock_for(intent.admission_idempotency_key),
            self._sessions.session_write_admission(session_id),
        ):
            resolver = self._sessions.path_resolver
            resolver.resolve_thread_node(session_id, thread_id)
            with closing(SessionControlStore(
                resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME,
            )) as control:
                existing = control.find_lease_by_operation(intent.admission_idempotency_key)
                reference = None if existing is None else existing.recovery_ref
                if reference is not None and reference.startswith(_CONTEXT_RECOVERY_REF):
                    raise RuntimeError("runtime source preimage 冲突：同一幂等键已用于仅发布上下文")
                original_wakeup = None if existing is None else self._saver.runtime_wakeup_for_admission(
                    session_id, thread_id, intent.admission_idempotency_key,
                )
                if original_wakeup is None:
                    if existing is not None and existing.state not in {"active", "settling"}:
                        raise RuntimeError("runtime wakeup 的原准入已结算，缺少可重放的原回执")
                    self._sessions.assert_new_work(session_id, thread_id)
                if existing is None:
                    selection = continuation_selection or await self._sessions.resolve_thread_input_selection(
                        session_id, thread_id, expected_agent_id=expected_agent_id,
                    )
                    frozen = [intent.execution_id, selection.agent_id, selection.model_plan_id]
                else:
                    if reference is None or not reference.startswith(_WAKEUP_RECOVERY_REF):
                        raise RuntimeError("runtime wakeup lease 缺少冻结选择")
                    frozen = json.loads(reference.removeprefix(_WAKEUP_RECOVERY_REF))
                execution_id, agent_id, model = frozen
                if execution_id != intent.execution_id:
                    raise RuntimeError("runtime wakeup lease 与冻结执行身份不一致")
                message_metadata = {**message.metadata, "backyard_model_plan_id": model}
                if original_wakeup is None:
                    # 模型选择可以等待；从这里到 source 与队列落盘均同步执行。
                    if authorize is not None:
                        authorize()
                    self._jobs.assert_session_control_open(session_id, thread_id)
                lease = control.create_or_get_lease(
                    operation_kind="context_control",
                    operation_identity=intent.admission_idempotency_key,
                    preimage_hash=sha256_jcs({
                        "session_id": session_id, "thread_id": thread_id,
                        "source_id": source_id, "prompt": message.content, "agent_id": agent_id,
                        "metadata": message_metadata, "queue_dispatch_policy": queue_dispatch_policy,
                        "background": background, "context_mode": context_mode,
                        "expected_agent_id": expected_agent_id,
                        "task_trigger": task_trigger,
                        **({"dispatch_prerequisite": asdict(dispatch_prerequisite)} if dispatch_prerequisite is not None else {}),
                    }).rsplit(":", 1)[1],
                    recovery_ref=_WAKEUP_RECOVERY_REF + canonical_json_bytes([execution_id, agent_id, model]).decode(),
                )
                if lease.state == "active":
                    lease = control.mark_lease_settling(
                        lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                    )
                created_at = lease.created_at
                wakeup = RuntimeExecutionWakeup(
                    session_id=session_id, thread_id=thread_id, source_id=source_id,
                    source_item_id=intent.notice_item_id, execution_id=intent.execution_id,
                    job_id=f"rjob_{digest}",
                    admission_idempotency_key=intent.admission_idempotency_key,
                    agent_id=agent_id, message_created_at=created_at,
                    gateway_id=get_current_gateway_id(), request_id=get_current_request_id(),
                    queue_dispatch_policy=queue_dispatch_policy,
                    lease_id=lease.lease_id, lifecycle_generation=lease.captured_lifecycle_generation,
                    lease_fencing_token=lease.fencing_token,
                )
                wakeup = self._saver.commit_runtime_source_wakeup(
                    wakeup, intent=intent,
                    message=HumanMessage(
                        id=intent.message_id, content=message.content,
                        response_metadata={
                            **message_metadata, "message_id": intent.message_id,
                            "created_at": created_at,
                        },
                    ),
                    state_message=state_message, background=background, task_trigger=task_trigger,
                    dispatch_prerequisite=dispatch_prerequisite,
                )
                if lease.state == "settling":
                    control.settle_lease(
                        lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token,
                        outcome="completed",
                    )
        return await self.dispatch(wakeup)

    async def dispatch(self, wakeup: RuntimeExecutionWakeup) -> MessageRunAccepted:
        return await self._dispatch(wakeup, terminal_only=False)

    async def settle_terminal_wakeup(self, wakeup: RuntimeExecutionWakeup) -> MessageRunAccepted:
        """在原锁和代次内补结算回执。此入口没有重新投递的权限。"""
        return await self._dispatch(wakeup, terminal_only=True)

    async def _dispatch(self, wakeup: RuntimeExecutionWakeup, *, terminal_only: bool) -> MessageRunAccepted:
        # 继续和取消先取得 Thread 准入；派发沿同一顺序，避免等待对方持有的 Session 写锁。
        async with (
            self._jobs.thread_input_admission(wakeup.session_id, wakeup.thread_id, require_open_admission=False),
            self._dispatch_locks.lock_for(wakeup.admission_idempotency_key),
        ):
            async with self._sessions.session_write_admission(wakeup.session_id):
                record = self._saver.execution_queue_record(wakeup.session_id, wakeup.thread_id, wakeup.job_id)
                if terminal_only:
                    if record.phase != "terminal":
                        raise RuntimeError(f"原唤醒尚未结算: {wakeup.job_id}")
                    if receipt := self._saver.runtime_wakeup_dispatch_receipt(wakeup):
                        return MessageRunAccepted.model_validate_json(receipt)
                resolver = self._sessions.path_resolver
                resolver.resolve_thread_node(wakeup.session_id, wakeup.thread_id)
                with closing(SessionControlStore(resolver.resolve_session_node(wakeup.session_id) / CONTROL_DATABASE_NAME)) as control:
                    lease = control.get_lease(wakeup.lease_id)
                    if (
                        control.get_fence() != ("active", wakeup.lifecycle_generation)
                        or lease.fencing_token != wakeup.lease_fencing_token
                        or lease.state not in {"settling", "completed"}
                    ):
                        raise RuntimeError("runtime wakeup 的生命周期准入或 lease fencing 已失效")
                    # source 已提交、lease 尚未终结的窗口以同一 identity 收敛。
                    if lease.state == "settling":
                        control.settle_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token, outcome="completed")
                if record.phase != "terminal":
                    self._sessions.assert_new_work(wakeup.session_id, wakeup.thread_id)
                generation = self._saver.claim_runtime_wakeup(wakeup)
            return await self._dispatch_claimed(wakeup, generation, terminal_only=terminal_only)


    async def _dispatch_claimed(
        self, wakeup: RuntimeExecutionWakeup, generation: int, *, terminal_only: bool,
    ) -> MessageRunAccepted:
        record = self._saver.execution_queue_record(wakeup.session_id, wakeup.thread_id, wakeup.job_id)
        message_id = record.input.message_id
        binding = record.input.execution_binding
        turn_id = record.cursor.admission.turn_id
        gateway_token = set_current_gateway_id(wakeup.gateway_id)
        request_token = set_current_request_id(wakeup.request_id)
        stage = "execution-outcome"
        try:
            outcome = self._saver.runtime_execution_outcome(wakeup.session_id, wakeup.thread_id, wakeup.execution_id)
            terminal = {"completed": "completed", "completed_empty": "completed", "failed": "failed",
                        "cancelled": "cancelled", "interrupted": "timed_out", "execution_lost": "failed"}
            if outcome in terminal:
                dispatch = JobDispatchSnapshotDTO(
                    session_id=wakeup.session_id, thread_id=wakeup.thread_id, job_id=wakeup.job_id,
                    job_status=cast(JobDispatchStatus, terminal[outcome]),
                    queued_jobs_ahead=0, queued_job_count=0, pending_job_count=0,
                )
            else:
                if terminal_only:
                    raise RuntimeError(f"原唤醒缺少执行终态: {wakeup.execution_id}")
                stage = "job-dispatch"
                if wakeup.queue_dispatch_policy != "after_execution":
                    raise RuntimeError(f"旧运行时唤醒须由原版本结算，保留原件: {wakeup.admission_idempotency_key}")
                message = self._saver.runtime_wakeup_message(wakeup)
                if message.id != message_id:
                    raise RuntimeError("runtime wakeup canonical input 与原队列消息身份不一致")
                dispatch = await self._jobs.start_job(
                    wakeup.session_id, str(message.content), thread_id=wakeup.thread_id,
                    execution_binding=binding,
                    agent_id=wakeup.agent_id, message_id=message_id,
                    message_created_at=wakeup.message_created_at,
                    message_metadata=dict(message.response_metadata),
                    queue_dispatch_policy=wakeup.queue_dispatch_policy,
                )
            accepted = MessageRunAccepted(message_id=message_id, job_id=wakeup.job_id, turn_id=turn_id,
                                          status=dispatch.job_status, dispatch=dispatch, thread_id=wakeup.thread_id)
            stage = "dispatch-receipt"
            self._saver.finish_runtime_wakeup(wakeup, dispatch_generation=generation,
                                            receipt=accepted.model_dump(mode="json"))
            return accepted
        except Exception as error:
            # 恢复账本只保存派发阶段和原准入身份，异常正文由同一诊断出口记录。
            self._saver.finish_runtime_wakeup(wakeup, dispatch_generation=generation,
                error=failure_detail(error, stage=stage, include_reason=False, label=(
                    f"runtime wakeup 派发失败: session_id={wakeup.session_id}, thread_id={wakeup.thread_id}, "
                    f"job_id={wakeup.job_id}, execution_id={wakeup.execution_id}, "
                    f"admission_idempotency_key={wakeup.admission_idempotency_key}, dispatch_generation={generation}"
                )))
            raise
        finally:
            reset_current_gateway_id(gateway_token)
            reset_current_request_id(request_token)

    async def start(self) -> None:
        """backend startup 只消费 catalog/thread 与 pending 状态索引。"""
        _revision, nodes = self._sessions.path_resolver.catalog_store.read_nodes_snapshot(kind="session")
        for node in nodes:
            if node.state != "active":
                continue
            session_id = node.node_id
            async with self._sessions.session_write_admission(session_id):
                self.recover_context_publications(session_id)
            with closing(SessionControlStore(
                self._sessions.path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME,
            )) as control:
                threads = (str(control.get_main_thread()["thread_id"]), *(row.thread_id for row in control.list_child_thread_rows()))
            for thread_id in threads:
                for wakeup in self._saver.pending_runtime_wakeups(session_id, thread_id):
                    if self._restore_wakeup is not None:
                        record = self._saver.execution_queue_record(session_id, thread_id, wakeup.job_id)
                        if record.phase == "queued" and not self._restore_wakeup(record):
                            continue
                    try:
                        await self.dispatch(wakeup)
                    except SessionArchiveConflictError:
                        # 归档停止由原 Job owner 结算已经持久接收的执行。
                        continue
