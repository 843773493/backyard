"""会话轮次重试、重新生成和编辑后继续的权威上下文回退。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from dataclasses import asdict
from typing import Literal
from uuid import uuid4

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.request_context import get_current_request_id

from app.abstractions.job_service import JobServiceProtocol, ThreadNotIdleError
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_identity import get_current_gateway_id
from app.core.phase_observer import observe_phase
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.session_thread_context import session_thread_owner_scope
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_queue import ComposerQueueReceipt
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.attachment import AttachmentRef
from app.schemas.internal_v2.common import MessageRole
from app.schemas.internal_v2.message import (
    MessageCreateRequest,
    MessageReplayAccepted,
    MessageReplayRequest,
)
from app.services.business.message_service import MessageService
from app.services.business.session_service import SessionService
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    message_snapshot,
    message_snapshot_metadata,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_replay import (
    TurnReplacement,
    replacement_checkpoint_id,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutTurnAnchor,
)
from app.services.mapping.message_content import (
    checkpoint_message_to_dto,
    is_user_visible_message,
)

CONTEXT_ONLY_NOTICE = "已移除目标消息及其后的会话上下文；工作区文件修改不会被撤销。"


class SessionTurnReplayService:
    """在精确 Thread 中回退上下文，并原子接收替换输入。"""

    def __init__(
        self,
        *,
        checkpointer: RolloutCheckpointSaver,
        message_service: MessageService,
        session_service: SessionService,
        job_service: JobServiceProtocol,
        attachment_holder: OperationHolderGate,
        publish_history_changed: Callable[[str, str], None],
        history_rewrite: Callable[[str, str], AbstractAsyncContextManager[None]],
    ) -> None:
        self._checkpointer = checkpointer
        self._message_service = message_service
        self._session_service = session_service
        self._job_service = job_service
        self._attachment_holder = attachment_holder
        self._publish_history_changed = publish_history_changed
        self._history_rewrite = history_rewrite

    async def replay_message(
        self,
        session_id: str,
        target_message_id: str,
        request: MessageReplayRequest,
    ) -> MessageReplayAccepted:
        return await self._replay(session_id, target_message_id, request, target_kind="message")

    async def replay_turn(
        self,
        session_id: str,
        turn_id: str,
        request: MessageReplayRequest,
        *, thread_id: str | None = None,
    ) -> MessageReplayAccepted:
        return await self._replay(session_id, turn_id, request, target_kind="turn", thread_id=thread_id)

    async def _replay(
        self,
        session_id: str,
        target_id: str,
        request: MessageReplayRequest,
        *,
        target_kind: Literal["message", "turn"],
        thread_id: str | None = None,
    ) -> MessageReplayAccepted:
        if not request.acknowledge_context_only:
            raise ValueError(
                "必须确认：操作会移除目标消息及其后的会话上下文，但不会撤销工作区文件修改"
            )

        if thread_id is None:
            thread_id = await self._session_service.resolve_main_thread(session_id)
        owner = MutationIntentOwner(session_id=session_id, thread_id=thread_id)
        operation_id = request.operation_id or str(uuid4())
        submission_hash = sha256_jcs({
            "action": "rewind_and_replace_turn", "target_id": target_id, "target_kind": target_kind,
            "request": request.model_dump(mode="json"),
        })

        async def read_receipt() -> ComposerQueueReceipt | None:
            return await run_sync_shielded(
                self._message_service.composer_receipt, session_id, thread_id, operation_id,
                submission_hash=submission_hash,
            )

        async def settle() -> None:
            receipt = await run_sync_shielded(
                self._message_service.composer_receipt, session_id, thread_id, operation_id,
            )
            if receipt is not None and receipt.submission_hash == submission_hash and receipt.disposition == "queued":
                await self._job_service.dispatch_composer_input(session_id, thread_id)

        async with self._attachment_holder.lock_for(session_id, exclusive=False):
            try:
                async with self._session_service.session_read_admission(session_id):
                    await self._session_service.resolve_thread(session_id, thread_id)
                    receipt = await read_receipt()
                if receipt is None:
                    receipt = await self._job_service.run_thread_idle_operation(
                        session_id, thread_id, lambda: self._replay_when_idle(
                            owner, target_id, request, target_kind, operation_id, submission_hash,
                        ),
                    )
            except ThreadNotIdleError as error:
                # 并发重试可能在同一个准入锁内先提交了本次操作。
                receipt = await read_receipt()
                if receipt is None:
                    raise ValueError(f"Thread 仍有未结任务，不能回退上下文: {error}") from error
            except BaseException:
                await run_cleanup_shielded(settle)
                raise
            if receipt.disposition == "queued":
                await self._job_service.dispatch_composer_input(session_id, thread_id)
                receipt = await read_receipt() or receipt
            async with self._session_service.session_read_admission(session_id):
                replaced_id = await run_sync_shielded(
                    self._checkpointer.read_replaced_message_id, session_id, thread_id, operation_id,
                )
        return MessageReplayAccepted(
            **asdict(receipt), session_id=session_id, thread_id=thread_id, action=request.action,
            replaced_message_id=replaced_id, notice=CONTEXT_ONLY_NOTICE,
        )

    async def _replay_when_idle(
        self, owner: MutationIntentOwner, target_id: str, request: MessageReplayRequest,
        target_kind: Literal["message", "turn"], operation_id: str, submission_hash: str,
    ) -> ComposerQueueReceipt:
        session_id = owner.session_id
        existing = await run_sync_shielded(
            self._message_service.composer_receipt, session_id, owner.thread_id, operation_id,
            submission_hash=submission_hash,
        )
        if existing is not None:
            return existing
        selection = await self._session_service.resolve_thread_input_selection(
            session_id, owner.thread_id, expected_revision=request.selection_revision,
        )
        if request.action != "edit_and_continue" and (
            request.content is not None or request.attachment_selection is not None or request.skill_selection is not None
        ):
            raise ValueError("重试或重新生成不接受替换正文、附件或技能")
        resolved = await run_sync_shielded(
            self._checkpointer.read_replay_target, session_id, owner.thread_id,
            target_id, target_kind=target_kind, require_latest_user=request.action != "edit_and_continue",
            require_assistant_reply=request.action == "regenerate",
            require_failed_execution=request.action == "retry_failed",
        )
        if resolved is None or not is_user_visible_message(resolved[1]):
            if target_kind == "turn":
                raise ValueError(f"当前有效上下文中不存在目标 Turn: turn_id={target_id}")
            raise ValueError(
                f"目标用户消息不在当前有效上下文中: message_id={target_id}"
            )
        replay, message = resolved
        target = checkpoint_message_to_dto(session_id, owner.thread_id, replay.message_ordinal, message)
        target_message_id = target.message_id
        if target.role != MessageRole.user:
            raise ValueError("轮次操作只能以用户消息为目标")
        target_turn_id = target.metadata.get("turn_id")
        if target_turn_id != replay.anchor.turn_id:
            raise RuntimeError(f"目标用户消息缺少权威 Turn identity: message_id={target_message_id}")

        attachments = (
            target.attachments if request.attachment_selection is None
            else request.attachment_selection.attachments
        )
        self._validate_action(
            request=request,
            is_latest_user=replay.is_latest_user,
            has_assistant_reply=replay.has_assistant_reply,
            attachments=attachments,
        )
        content = target.content if request.content is None else request.content.strip()
        replacement = await self._message_service.prepare_user_input(
            session_id,
            MessageCreateRequest(
                role=MessageRole.user,
                content=content,
                attachments=list(attachments),
                skill_selection=request.skill_selection,
                metadata={
                    "replay_action": request.action,
                    "replaced_message_id": target_message_id,
                },
            ),
            thread_id=owner.thread_id, retained_skill_content=message.content,
        )
        async with self._session_service.session_write_admission(session_id, thread_id=owner.thread_id):
            with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
                rewind = await self._prepare_replacement(
                    owner=owner, anchor=replay.anchor, message_version=replay.message_version,
                    target_message_id=target_message_id, action=request.action, operation_id=operation_id,
                )
            receipt: ComposerQueueReceipt | None = None

            async def commit() -> None:
                nonlocal receipt
                async with self._history_rewrite(owner.session_id, owner.thread_id):
                    receipt = await run_sync_shielded(
                        self._message_service.enqueue_composer_input, replacement,
                        operation_id=operation_id, submission_hash=submission_hash, delivery="after_execution",
                        agent_id=selection.agent_id, model_plan_id=selection.model_plan_id,
                        reasoning_effort=selection.reasoning_effort, gateway_id=get_current_gateway_id(),
                        request_id=get_current_request_id(), replacement=rewind,
                    )
                    self._publish_history_changed(owner.session_id, owner.thread_id)
                    await observe_phase(target_message_id, "session.turn_replay.rewind_committed")

            await run_cleanup_shielded(commit, propagate_cancel=True)
            assert receipt is not None
            return receipt

    @staticmethod
    def _validate_action(
        *,
        request: MessageReplayRequest,
        is_latest_user: bool,
        has_assistant_reply: bool,
        attachments: Sequence[AttachmentRef],
    ) -> None:
        if request.action == "edit_and_continue":
            if request.content is None or (not request.content.strip() and not attachments):
                raise ValueError("编辑并从此处继续需要正文或附件")
            return

        if not is_latest_user:
            raise ValueError("重试或重新生成只能作用于当前最后一个用户轮次")
        if request.action == "regenerate":
            if not has_assistant_reply:
                raise ValueError("目标轮次没有可重新生成的 Assistant 回复")
            return

    async def _prepare_replacement(
        self,
        *,
        owner: MutationIntentOwner,
        anchor: RolloutTurnAnchor,
        message_version: str,
        target_message_id: str,
        action: str,
        operation_id: str,
    ) -> TurnReplacement:
        # 先解析所有 replay 必需的下一版本。这个校验必须发生在 rewind
        # 之前，否则损坏的 channel version 会留下只有回退、没有新 checkpoint
        # 的半完成状态。
        next_messages_version = self._checkpointer.get_next_version(
            message_version,
            None,
        )

        # 消息入口与 Turn 入口共用 canonical anchor；固定 checkpoint 的
        # messages channel 可以为空，不能据此推断历史 selection 的截断点。
        base_messages = await run_sync_shielded(
            self._checkpointer.read_replay_prefix, owner.session_id, owner.thread_id, anchor,
        )
        # 框架状态与 CSM 追踪控制态取输入前的冻结 header；canonical 正文及
        # activation 引用仍由来源 checkpoint 和精确 cut 独立决定。
        base = await self._checkpointer.aget_tuple(
            build_checkpoint_config(
                owner.thread_id, checkpoint_id=anchor.state_header_checkpoint_id
            )
        )
        if base is None:
            raise RuntimeError("Turn replay 无法读取截断前的冻结状态 header")
        checkpoint = deepcopy(base.checkpoint)
        channel_values = checkpoint.get("channel_values")
        channel_versions = checkpoint.get("channel_versions")
        if not isinstance(channel_values, dict):
            raise TypeError("回退 checkpoint.channel_values 必须是 dict")
        if not isinstance(channel_versions, dict):
            raise TypeError("回退 checkpoint.channel_versions 必须是 dict")

        channel_values["messages"] = message_snapshot(base_messages)
        new_versions: dict[str, str] = {}
        channel_versions["messages"] = next_messages_version
        new_versions["messages"] = next_messages_version
        checkpoint["channel_values"] = channel_values
        checkpoint["channel_versions"] = channel_versions
        checkpoint["id"] = replacement_checkpoint_id(operation_id)
        checkpoint["pending_sends"] = []
        checkpoint["updated_channels"] = list(new_versions)
        return TurnReplacement(
            anchor=anchor,
            checkpoint=checkpoint,
            metadata={
                **message_snapshot_metadata(base.metadata),
                "source": "session_turn_replay",
                "step": -1,
                "writes": {},
                "replay_action": action,
                "replaced_message_id": target_message_id,
                "workspace_changes_reverted": False,
            },
            new_versions=new_versions,
        )
