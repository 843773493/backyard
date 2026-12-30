from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.request_context import get_current_request_id

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.execution_identity import get_current_gateway_id
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.gateway.channels import ChannelThreadContextRequest, channel_reference
from app.schemas.internal_v2.message import (
    ComposerInputAccepted,
    MessageRunRequest,
    MessageSubmissionResultDTO,
)
from app.services.business.message_service import MessageService
from app.services.business.session_service import SessionService
from app.services.infrastructure.gateway_channel_client import GatewayChannelClient
from app.services.orchestration.thread_recovery import ThreadRecovery

_RESERVED_INTERNAL_METADATA_KEYS = frozenset(
    {
        "internal",
        "channel_reference",
        "structured_prompt_kind",
        "structured_prompt_schema_version",
        "internal_display_kind",
    }
)


@dataclass(frozen=True, slots=True)
class ComposerInputNotReceived:
    error: Exception


class SessionMessageOrchestrator:
    """协调用户 Composer 输入和 Thread 引导的准入、接收与对账。"""

    def __init__(
        self,
        *,
        message_service: MessageService,
        preparation_connections: Callable[[str, str], AbstractAsyncContextManager[object]],
        session_service: SessionService,
        job_service: JobServiceProtocol,
        attachment_holder: OperationHolderGate,
        wake_model_for_steering: Callable[[str, str], None],
        gateway_channel_client: GatewayChannelClient | None = None,
        thread_recovery: ThreadRecovery | None = None,
    ) -> None:
        self._gateway_channel_client = gateway_channel_client
        self._thread_recovery = thread_recovery
        self._message_service = message_service
        self._preparation_connections = preparation_connections
        self._session_service = session_service
        self._job_service = job_service
        self._attachment_holder = attachment_holder
        self._wake_model_for_steering = wake_model_for_steering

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
        preimage = payload.model_dump(mode="json", by_alias=True)
        if payload.run.delivery == "after_execution":
            # 普通发送仍沿原冻结预像对账，引导使用现行投递字段。
            preimage["run"]["queue_dispatch_policy"] = preimage["run"].pop("delivery")
        submission_hash = sha256_jcs(preimage)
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
                incoming = payload.message
                source = incoming.metadata.get("channel_source")
                if source is not None and not payload.operation_id.startswith("channel_"):
                    # 普通输入仍可携带外部元数据，但不得被历史和模型当作可信来源。
                    incoming = incoming.model_copy(update={"metadata": {
                        key: value for key, value in incoming.metadata.items() if key != "channel_source"
                    }})
                if payload.operation_id.startswith("channel_"):
                    client = self._gateway_channel_client
                    if client is None or not isinstance(source, dict):
                        raise ValueError("通道来源必须由 Gateway 按原操作投递")
                    projection = await client.context(ChannelThreadContextRequest(
                        owner=client.owner(session_id, target), source_operation_id=payload.operation_id,
                    ))
                    verified = projection.source
                    sender = projection.source_sender
                    if verified is None or sender is None or projection.source_message_id != source["source_message_id"]:
                        raise ValueError("无法核实原通道消息")
                    chat = verified.chat
                    expected = {
                        "gateway_id": projection.owner.gateway_id, "package_id": chat.provider.package_id,
                        "plugin_id": chat.provider.plugin_id, "provider_id": chat.provider.provider_id,
                        "account_id": chat.account_id, "tenant_id": chat.tenant_id, "conversation_kind": chat.conversation_kind,
                        "conversation_id": chat.conversation_id, "topic_id": chat.topic_id,
                        "source_message_id": projection.source_message_id, "sender_id": sender.sender_id,
                        "sender_name": sender.display_name,
                    }
                    if expected != source:
                        raise ValueError("通道来源与原投递不一致")
                    incoming = incoming.model_copy(update={"metadata": {
                        **incoming.metadata, "channel_reference": channel_reference(projection.owner, verified.binding_revision),
                    }})
                message = await self._message_service.prepare_user_input(session_id, incoming, thread_id=target)
                async with self._session_service.session_write_admission(session_id, thread_id=target):
                    admission_started = True
                    return await run_sync_shielded(
                        self._message_service.enqueue_composer_input, message, operation_id=payload.operation_id,
                        submission_hash=submission_hash, delivery=payload.run.delivery,
                        agent_id=selection.agent_id, model_plan_id=selection.model_plan_id,
                        reasoning_effort=selection.reasoning_effort,
                        gateway_id=get_current_gateway_id(), request_id=get_current_request_id(),
                    )

        async def settle() -> None:
            # 先释放受理窗口；取消发生在提交后也必须交给原队首派发。
            if (known := await run_sync_shielded(
                self._message_service.composer_receipt, session_id, target, payload.operation_id,
            )) is not None and known.submission_hash == submission_hash and known.disposition in {"queued", "pending_steering"}:
                if known.disposition == "pending_steering":
                    self._wake_model_for_steering(session_id, target)
                await self._job_service.dispatch_composer_input(session_id, target)

        # 同一次提交的查重、入队、领取与回执查询复用空闲连接。事务和锁仍由各自操作持有。
        async with self._preparation_connections(session_id, target):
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
                if receipt.disposition in {"queued", "pending_steering"}:
                    if receipt.disposition == "pending_steering":
                        self._wake_model_for_steering(session_id, target)
                    opened = await self._job_service.dispatch_composer_input(session_id, target)
                    # 只有本次提交恰好打开了自己的队首，才能沿用启动事务的回执。
                    if (opened is not None and opened.operation_id == payload.operation_id
                            and opened.submission_hash == submission_hash):
                        receipt = opened
                    else:
                        receipt = await original() or receipt
            return ComposerInputAccepted(session_id=session_id, thread_id=target, **asdict(receipt))

    async def steer_queued_input(
        self, session_id: str, thread_id: str, *, message_id: str, operation_id: str, expected_revision: int,
    ) -> ComposerInputAccepted:
        receipt = None

        def persist() -> None:
            nonlocal receipt
            receipt = self._message_service.steer_queued_input(
                session_id, thread_id, message_id=message_id, operation_id=operation_id, expected_revision=expected_revision,
            )

        async def transfer() -> None:
            async with (
                self._job_service.thread_input_admission(session_id, thread_id),
                self._session_service.session_write_admission(session_id, thread_id=thread_id),
            ):
                await run_sync_shielded(persist)

        try:
            await self._job_service.run_session_preparation(session_id, transfer, thread_id=thread_id)
        finally:
            if receipt is not None and receipt.disposition == "pending_steering":
                # 提交后的断连仍把原输入交给派发 owner。
                self._wake_model_for_steering(session_id, thread_id)
                await run_cleanup_shielded(lambda: self._job_service.dispatch_composer_input(session_id, thread_id))
        assert receipt is not None
        receipt = await run_sync_shielded(
            self._message_service.composer_receipt, session_id, thread_id, receipt.operation_id,
        ) or receipt
        return ComposerInputAccepted(session_id=session_id, thread_id=thread_id, **asdict(receipt))

    async def message_submission(self, session_id: str, thread_id: str, operation_id: str) -> MessageSubmissionResultDTO:
        if self._thread_recovery is not None:
            await self._thread_recovery.ensure_ready(session_id, thread_id, observe=True)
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
