from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.request_context import get_current_request_id

from app.abstractions.internal_message import (
    PreparedInternalMessage,
)
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.execution_identity import get_current_gateway_id
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.shielded_cleanup import run_sync_shielded
from app.core.turn_execution_scope import TurnExecutionScopeRegistry
from app.domain.itemized.execution_steering import ExecutionSteerReceipt
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.message import (
    ComposerInputAccepted,
    ExecutionSteerReceiptDTO,
    ExecutionSteerRequest,
    MessageCreateRequest,
    MessageRunRequest,
    MessageSubmissionResultDTO,
)
from app.services.business.message_service import MessageService
from app.services.business.session_service import SessionService

_RESERVED_INTERNAL_METADATA_KEYS = frozenset(
    {
        "internal",
        "structured_prompt_kind",
        "structured_prompt_schema_version",
        "internal_display_kind",
    }
)


@dataclass(frozen=True, slots=True)
class ComposerInputNotReceived:
    error: Exception


class SessionMessageOrchestrator:
    """协调用户 Composer 输入与执行中补充的准入、接收和对账。"""

    def __init__(
        self,
        *,
        message_service: MessageService,
        session_service: SessionService,
        job_service: JobServiceProtocol,
        attachment_holder: OperationHolderGate,
        execution_scope_registry: TurnExecutionScopeRegistry,
    ) -> None:
        self._message_service = message_service
        self._session_service = session_service
        self._job_service = job_service
        self._attachment_holder = attachment_holder
        self._execution_scope_registry = execution_scope_registry

    @staticmethod
    def _reject_internal_metadata_on_user_path(
        metadata: dict[str, object] | None,
    ) -> None:
        if metadata is not None and not _RESERVED_INTERNAL_METADATA_KEYS.isdisjoint(
            metadata
        ):
            raise ValueError(
                "普通用户消息不得携带保留的内部结构 metadata"
            )

    async def submit_user_message(
        self, session_id: str, payload: MessageRunRequest, *, thread_id: str | None = None,
    ) -> ComposerInputAccepted | ComposerInputNotReceived:
        """幂等冻结 Composer 输入；只有 dispatch owner 能将队首提升为执行。"""
        self._reject_internal_metadata_on_user_path(payload.message.metadata)
        submission_hash = sha256_jcs(payload.model_dump(mode="json", by_alias=True))
        target = thread_id if thread_id is not None else await self._session_service.resolve_main_thread(session_id)

        async def original():
            return await run_sync_shielded(
                self._message_service.composer_receipt, session_id, target, payload.operation_id,
                submission_hash=submission_hash,
            )

        receipt_absent = False
        admission_started = False

        async def submit():
            nonlocal receipt_absent, admission_started
            self._session_service.path_resolver.resolve_thread_node(session_id, target)
            async with (
                self._attachment_holder.lock_for(session_id, exclusive=False),
                self._job_service.thread_input_admission(session_id, target),
            ):
                if receipt := await original():
                    return receipt
                receipt_absent = True
                selection = await self._session_service.resolve_thread_input_selection(
                    session_id, target, expected_revision=payload.selection_revision, agent_id=payload.run.agent_id,
                )
                message = await self._message_service.prepare_user_input(session_id, payload.message, thread_id=target)
                async with self._session_service.session_write_admission(session_id, thread_id=target):
                    admission_started = True
                    return await run_sync_shielded(
                        self._message_service.enqueue_composer_input, message, operation_id=payload.operation_id,
                        submission_hash=submission_hash, delivery=payload.run.queue_dispatch_policy,
                        agent_id=selection.agent_id, model_plan_id=selection.model_plan_id,
                        reasoning_effort=selection.reasoning_effort,
                        gateway_id=get_current_gateway_id(), request_id=get_current_request_id(),
                    )

        async def settle() -> None:
            # 先释放受理窗口；取消发生在提交后也必须交给原队首派发。
            if (known := await run_sync_shielded(
                self._message_service.composer_receipt, session_id, target, payload.operation_id,
            )) is not None and known.submission_hash == submission_hash and known.disposition == "queued":
                await self._job_service.dispatch_composer_input(session_id, target)

        try:
            receipt = await self._job_service.run_session_preparation(session_id, submit, thread_id=target)
        except SessionArchiveConflictError as error:
            async with self._session_service.session_read_admission(session_id):
                await self._session_service.resolve_thread(session_id, target)
                receipt = await original()
                if receipt is None:
                    return ComposerInputNotReceived(error)
        except BaseException as error:
            if admission_started:
                await run_cleanup_shielded(settle)
            elif receipt_absent and isinstance(error, Exception):
                return ComposerInputNotReceived(error)
            raise
        else:
            if receipt.disposition == "queued":
                await self._job_service.dispatch_composer_input(session_id, target)
                receipt = await original() or receipt
        return ComposerInputAccepted(session_id=session_id, thread_id=target, **asdict(receipt))

    async def submit_execution_steer(self, session_id: str, thread_id: str, execution_id: str,
                                      payload: ExecutionSteerRequest) -> ExecutionSteerReceiptDTO:
        self._reject_internal_metadata_on_user_path(payload.message.metadata)
        submission_hash = sha256_jcs({
            "schema": "execution-steer-submission:v1", "operation": "steer",
            "session_id": session_id, "thread_id": thread_id, "execution_id": execution_id,
            "request": payload.model_dump(mode="json", by_alias=True),
        })

        return await self._submit_execution_steer(
            session_id, thread_id, execution_id, payload.operation_id, submission_hash, payload.message,
        )

    async def submit_collaboration_steer(
        self, session_id: str, thread_id: str, execution_id: str, *, operation_id: str,
        source_execution_id: str | None, message: PreparedInternalMessage,
        authorize: Callable[[], None] | None = None,
    ) -> ExecutionSteerReceiptDTO:
        submission_hash = sha256_jcs({
            "schema": "execution-steer-submission:v1", "operation": "collaboration_steer",
            "session_id": session_id, "thread_id": thread_id, "execution_id": execution_id,
            "source_execution_id": source_execution_id, "content": message.content, "metadata": message.metadata,
        })
        return await self._submit_execution_steer(
            session_id, thread_id, execution_id, operation_id, submission_hash, message,
            source_invocation_id=source_execution_id or operation_id, authorize=authorize,
        )

    async def _submit_execution_steer(
        self, session_id: str, thread_id: str, execution_id: str, operation_id: str, submission_hash: str,
        input_message: MessageCreateRequest | PreparedInternalMessage, *, source_invocation_id: str | None = None,
        authorize: Callable[[], None] | None = None,
    ) -> ExecutionSteerReceiptDTO:
        async def read_receipt() -> ExecutionSteerReceipt | None:
            return await run_sync_shielded(
                self._message_service.get_execution_steer_receipt, session_id, thread_id, execution_id,
                operation_id, submission_hash=submission_hash,
            )

        async def submit() -> ExecutionSteerReceipt:
            self._session_service.path_resolver.resolve_thread_node(session_id, thread_id)
            user_input = isinstance(input_message, MessageCreateRequest)
            async with (
                self._attachment_holder.lock_for(session_id, exclusive=False) if user_input else nullcontext(),
                self._job_service.thread_input_admission(session_id, thread_id),
            ):
                original = await read_receipt()
                if original is not None:
                    return original
                message = (await self._message_service.prepare_user_input(session_id, input_message, thread_id=thread_id)
                           if isinstance(input_message, MessageCreateRequest) else input_message)
                # 附件准备后由原 SQLite 接受事务重新核对精确目标，不能改投后继执行。
                scope = self._execution_scope_registry.execution_scope(session_id, thread_id, execution_id)
                inbox = None if scope is None else scope.control_inbox
                async with inbox.control_lock if inbox is not None else nullcontext():
                    receipt = None

                    async def notify_committed() -> None:
                        # 接收提交后 pin 结算失败或调用方取消，也必须唤醒原执行。
                        committed = receipt or await read_receipt()
                        if committed is not None:
                            target_scope = scope or self._execution_scope_registry.execution_scope(
                                session_id, thread_id, execution_id,
                            )
                            if target_scope is not None:
                                target_scope.model_steer_changed.set()
                            self._job_service.notify_execution_input_changed(session_id, thread_id)

                    try:
                        async with self._session_service.session_write_admission(session_id, thread_id=thread_id):
                            if authorize is not None:
                                authorize()
                            receipt = await run_sync_shielded(
                                self._message_service.accept_execution_steer, session_id, thread_id, message,
                                execution_id=execution_id, operation_id=operation_id,
                                submission_hash=submission_hash, source_invocation_id=source_invocation_id,
                            )
                        return receipt
                    finally:
                        await run_cleanup_shielded(notify_committed)

        try:
            receipt = await self._job_service.run_session_preparation(session_id, submit, thread_id=thread_id)
        except SessionArchiveConflictError:
            async with self._session_service.session_read_admission(session_id):
                await self._session_service.resolve_thread(session_id, thread_id)
                receipt = await read_receipt()
            if receipt is None:
                raise
        return ExecutionSteerReceiptDTO.model_validate(receipt)

    def notify_withdrawn_steer(self, session_id: str, thread_id: str, execution_id: str) -> None:
        scope = self._execution_scope_registry.execution_scope(session_id, thread_id, execution_id)
        if scope is not None:
            scope.model_steer_changed.set()
        self._job_service.notify_execution_input_changed(session_id, thread_id)

    async def get_execution_steer_receipt(self, session_id: str, thread_id: str, execution_id: str,
                               operation_id: str) -> ExecutionSteerReceiptDTO:
        async with self._session_service.session_read_admission(session_id):
            self._session_service.path_resolver.resolve_thread_node(session_id, thread_id)
            receipt = await run_sync_shielded(self._message_service.get_execution_steer_receipt,
                session_id, thread_id, execution_id, operation_id)
            if receipt is None:
                raise KeyError(f"steer 操作不存在: {operation_id}")
            return ExecutionSteerReceiptDTO.model_validate(receipt)

    async def message_submission(self, session_id: str, thread_id: str, operation_id: str) -> MessageSubmissionResultDTO:
        async with self._session_service.session_read_admission(session_id):
            self._session_service.path_resolver.resolve_thread_node(session_id, thread_id)
            receipt = await run_sync_shielded(self._message_service.composer_receipt, session_id, thread_id, operation_id)
            accepted = None if receipt is None else ComposerInputAccepted(
                session_id=session_id, thread_id=thread_id, **asdict(receipt),
            )
            return MessageSubmissionResultDTO(
                session_id=session_id, thread_id=thread_id, operation_id=operation_id,
                status="unknown" if accepted is None else "accepted", accepted=accepted,
            )
