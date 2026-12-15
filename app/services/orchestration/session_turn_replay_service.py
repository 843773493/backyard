"""会话轮次重试、重新生成和编辑后继续的权威上下文回退。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from typing import Literal, Protocol
from uuid import uuid4

from app.abstractions.job_service import JobServiceProtocol, ThreadNotIdleError
from app.core.checkpoint_config import build_checkpoint_config
from app.core.session_control_store.contracts import ThreadSelection
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.session_thread_context import session_thread_owner_scope
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.attachment import AttachmentRef
from app.schemas.internal_v2.common import MessageRole
from app.schemas.internal_v2.message import (
    MessageCreateRequest,
    MessageDTO,
    MessageReplayAccepted,
    MessageReplayRequest,
    MessageRunAccepted,
)
from app.services.business.message_service import MessageService
from app.services.business.session_service import SessionService
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    message_snapshot,
    message_snapshot_metadata,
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

class PreparedMessageDispatcher(Protocol):
    async def dispatch_prepared_message(
        self,
        session_id: str,
        message: MessageDTO,
        *,
        selection: ThreadSelection,
        prepare_context: Callable[[], Awaitable[None]],
    ) -> MessageRunAccepted: ...


class SessionTurnReplayService:
    """定位主线程的 Message/Turn，回退上下文后创建替换消息并重新派发。"""

    def __init__(
        self,
        *,
        checkpointer: RolloutCheckpointSaver,
        message_service: MessageService,
        session_service: SessionService,
        job_service: JobServiceProtocol,
        dispatcher: PreparedMessageDispatcher,
        attachment_holder: OperationHolderGate,
    ) -> None:
        self._checkpointer = checkpointer
        self._message_service = message_service
        self._session_service = session_service
        self._job_service = job_service
        self._dispatcher = dispatcher
        self._attachment_holder = attachment_holder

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
    ) -> MessageReplayAccepted:
        return await self._replay(session_id, turn_id, request, target_kind="turn")

    async def _replay(
        self,
        session_id: str,
        target_id: str,
        request: MessageReplayRequest,
        *,
        target_kind: Literal["message", "turn"],
    ) -> MessageReplayAccepted:
        if not request.acknowledge_context_only:
            raise ValueError(
                "必须确认：操作会移除目标消息及其后的会话上下文，但不会撤销工作区文件修改"
            )

        async with self._attachment_holder.lock_for(session_id, exclusive=False):
            owner = MutationIntentOwner(
                session_id=session_id,
                thread_id=await self._session_service.resolve_main_thread(session_id),
            )
            try:
                return await self._job_service.run_thread_idle_operation(
                    session_id, owner.thread_id, lambda: self._replay_when_idle(owner, target_id, request, target_kind),
                )
            except ThreadNotIdleError as error:
                raise ValueError(f"会话主线程仍有运行中任务，不能回退上下文: {error}") from error

    async def _replay_when_idle(
        self, owner: MutationIntentOwner, target_id: str, request: MessageReplayRequest,
        target_kind: Literal["message", "turn"],
    ) -> MessageReplayAccepted:
        session_id = owner.session_id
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
        replacement = await self._message_service.create(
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
            retained_skill_content=message.content,
        )
        async def rewind() -> None:
            with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
                await self._rewind_and_write_checkpoint(
                    owner=owner,
                    anchor=replay.anchor,
                    message_version=replay.message_version,
                    target_message_id=target_message_id,
                    action=request.action,
                )
        accepted = await self._dispatcher.dispatch_prepared_message(
            session_id,
            replacement,
            selection=selection, prepare_context=rewind,
        )
        return MessageReplayAccepted(
            **accepted.model_dump(),
            session_id=session_id,
            action=request.action,
            replaced_message_id=target_message_id,
            workspace_changes_reverted=False,
            notice=CONTEXT_ONLY_NOTICE,
        )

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

    async def _rewind_and_write_checkpoint(
        self,
        *,
        owner: MutationIntentOwner,
        anchor: RolloutTurnAnchor,
        message_version: str,
        target_message_id: str,
        action: str,
    ) -> None:
        # 先解析所有 replay 必需的下一版本。这个校验必须发生在 rewind
        # 之前，否则损坏的 channel version 会留下只有回退、没有新 checkpoint
        # 的半完成状态。
        next_messages_version = self._checkpointer.get_next_version(
            message_version,
            None,
        )

        # 消息入口与 Turn 入口共用 canonical anchor；固定 checkpoint 的
        # messages channel 可以为空，不能据此推断历史 selection 的截断点。
        config = build_checkpoint_config(owner.thread_id)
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
        active_config = await self._checkpointer.arewind_to_turn(
            config,
            turn_id=anchor.turn_id,
            anchor_mode="before",
            frozen_anchor=anchor,
        )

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
        checkpoint["id"] = str(uuid4())
        checkpoint["pending_sends"] = []
        checkpoint["updated_channels"] = list(new_versions)
        await self._checkpointer.aput(
            config=active_config,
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
