"""会话轮次重试、重新生成和编辑后继续的权威上下文回退。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from typing import Literal, Protocol
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.checkpoint.base import CheckpointTuple

from app.abstractions.job_service import JobServiceProtocol
from app.core.checkpoint_config import build_checkpoint_config
from app.core.job_event_bus import EventType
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
from app.services.business.job.lifecycle import (
    FAILED_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
)
from app.services.business.message_service import MessageService
from app.services.business.session_service import SessionService
from app.services.business.session_turn_history.visible_page import visible_message_page
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    message_snapshot,
    message_snapshot_metadata,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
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


class FailedJobTraceReader(Protocol):
    def iter_message_job_events(self, session_id: str, message_id: str) -> Iterable[object]: ...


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
        trace_event_store: FailedJobTraceReader,
        attachment_holder: OperationHolderGate,
    ) -> None:
        self._checkpointer = checkpointer
        self._message_service = message_service
        self._session_service = session_service
        self._job_service = job_service
        self._dispatcher = dispatcher
        self._trace_event_store = trace_event_store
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
            async with self._job_service.thread_input_admission(session_id, owner.thread_id):
                await self._assert_thread_idle(owner)
                selection = await self._session_service.resolve_thread_input_selection(
                    session_id, owner.thread_id, expected_revision=request.selection_revision,
                )
                # 同一次输入准入内，目标验证与回退共用已恢复的完整快照。
                latest = await self._message_service.load_checkpoint_tuple(
                    session_id, owner.thread_id,
                )
                visible_messages: list[MessageDTO] = []
                if latest is not None:
                    visible_messages = visible_message_page(
                        self._message_service.visible_messages_from_checkpoint(
                            session_id, owner.thread_id, latest,
                        ),
                        session_id=session_id,
                        thread_id=owner.thread_id,
                        checkpoint_id=latest.checkpoint["id"],
                        limit=100_000,
                        cursor=None,
                    ).items
                target_index = next(
                    (
                        index
                        for index, message in enumerate(visible_messages)
                        if (
                            message.role == MessageRole.user
                            and message.metadata.get("turn_id") == target_id
                            if target_kind == "turn"
                            else message.message_id == target_id
                        )
                    ),
                    -1,
                )
                if latest is None or target_index < 0:
                    if target_kind == "turn":
                        raise ValueError(f"当前有效上下文中不存在目标 Turn: turn_id={target_id}")
                    raise ValueError(
                        f"目标用户消息不在当前有效上下文中: message_id={target_id}"
                    )
                target = visible_messages[target_index]
                target_message_id = target.message_id
                if target.role != MessageRole.user:
                    raise ValueError("轮次操作只能以用户消息为目标")
                target_turn_id = target.metadata.get("turn_id")
                if not isinstance(target_turn_id, str) or not target_turn_id:
                    raise RuntimeError(f"目标用户消息缺少权威 Turn identity: message_id={target_message_id}")

                attachments = (
                    target.attachments if request.attachment_selection is None
                    else request.attachment_selection.attachments
                )
                await self._validate_action(
                    session_id=session_id,
                    request=request,
                    target=target,
                    target_index=target_index,
                    visible_messages=visible_messages,
                    attachments=attachments,
                )
                content = target.content if request.content is None else request.content.strip()
                replacement = await self._message_service.create(
                    session_id,
                    MessageCreateRequest(
                        role=MessageRole.user,
                        content=content,
                        attachments=list(attachments),
                        metadata={
                            "replay_action": request.action,
                            "replaced_message_id": target_message_id,
                        },
                    ),
                )
                removed_message_count = 0

                async def rewind() -> None:
                    nonlocal removed_message_count
                    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
                        removed_message_count = await self._rewind_and_write_checkpoint(
                            owner=owner,
                            latest=latest,
                            target_message_id=target_message_id,
                            target_turn_id=target_turn_id,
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
                    removed_message_count=removed_message_count,
                    workspace_changes_reverted=False,
                    notice=CONTEXT_ONLY_NOTICE,
                )

    async def _assert_thread_idle(self, owner: MutationIntentOwner) -> None:
        active = [
            job
            for job in await self._job_service.list(session_id=owner.session_id)
            if job.thread_id == owner.thread_id and job.status not in TERMINAL_JOB_STATUSES
        ]
        if active:
            details = ", ".join(f"{job.job_id}:{job.status.value}" for job in active)
            raise ValueError(f"会话主线程仍有运行中任务，不能回退上下文: {details}")

    async def _validate_action(
        self,
        *,
        session_id: str,
        request: MessageReplayRequest,
        target: MessageDTO,
        target_index: int,
        visible_messages: list[MessageDTO],
        attachments: Sequence[AttachmentRef],
    ) -> None:
        if request.action == "edit_and_continue":
            if request.content is None or (not request.content.strip() and not attachments):
                raise ValueError("编辑并从此处继续需要正文或附件")
            return

        user_messages = [
            message for message in visible_messages if message.role == MessageRole.user
        ]
        if not user_messages or user_messages[-1].message_id != target.message_id:
            raise ValueError("重试或重新生成只能作用于当前最后一个用户轮次")
        if request.content is not None or request.attachment_selection is not None:
            raise ValueError("重试或重新生成不接受替换正文或附件")

        following = visible_messages[target_index + 1 :]
        if request.action == "regenerate":
            if not any(message.role == MessageRole.assistant for message in following):
                raise ValueError("目标轮次没有可重新生成的 Assistant 回复")
            return

        if request.action == "retry_failed":
            if not await self._turn_has_failed(session_id, target.message_id):
                raise ValueError("目标轮次不是失败轮次")
            return

        raise ValueError(f"未知轮次操作: {request.action}")

    async def _turn_has_failed(self, session_id: str, message_id: str) -> bool:
        matching_jobs = [
            job
            for job in await self._job_service.list(session_id=session_id)
            if job.message_id == message_id
        ]
        if not matching_jobs:
            if await run_sync_shielded(self._trace_has_failed_job, session_id, message_id):
                return True
            raise ValueError(f"目标轮次缺少对应 Job: message_id={message_id}")
        matching_jobs.sort(key=lambda job: job.created_at)
        return matching_jobs[-1].status in FAILED_JOB_STATUSES

    def _trace_has_failed_job(self, session_id: str, message_id: str) -> bool:
        job_message_ids: dict[str, str] = {}
        terminal_statuses: dict[str, str] = {}
        for event in self._trace_event_store.iter_message_job_events(session_id, message_id):
            event_type = getattr(event, "type", None)
            job_id = getattr(event, "job_id", None)
            payload = getattr(event, "payload", None)
            if not isinstance(job_id, str) or payload is None:
                continue
            if event_type == EventType.JOB_CREATED:
                created_message_id = getattr(payload, "message_id", None)
                if isinstance(created_message_id, str):
                    job_message_ids[job_id] = created_message_id
            elif event_type in {
                EventType.JOB_COMPLETED,
                EventType.JOB_CANCELLED,
                EventType.JOB_FAILED,
                EventType.SESSION_INTERRUPTED,
            }:
                terminal_statuses[job_id] = event_type

        return any(
            job_message_id == message_id
            and terminal_statuses.get(job_id)
            in {EventType.JOB_FAILED, EventType.SESSION_INTERRUPTED}
            for job_id, job_message_id in job_message_ids.items()
        )

    async def _rewind_and_write_checkpoint(
        self,
        *,
        owner: MutationIntentOwner,
        latest: CheckpointTuple,
        target_message_id: str,
        target_turn_id: str,
        action: str,
    ) -> int:
        latest_messages = latest.checkpoint["channel_values"]["messages"]
        target_raw_index = self._message_index(latest_messages, target_message_id)
        if target_raw_index < 0:
            raise ValueError(
                f"目标用户消息不在最新 checkpoint 中: message_id={target_message_id}"
            )

        latest_versions = latest.checkpoint.get("channel_versions")
        if not isinstance(latest_versions, dict):
            raise TypeError("最新 checkpoint.channel_versions 必须是 dict")
        # 先解析所有 replay 必需的下一版本。这个校验必须发生在 rewind
        # 之前，否则损坏的 channel version 会留下只有回退、没有新 checkpoint
        # 的半完成状态。
        next_messages_version = self._checkpointer.get_next_version(
            latest_versions.get("messages"),
            None,
        )

        # 消息入口与 Turn 入口共用 canonical anchor；固定 checkpoint 的
        # messages channel 可以为空，不能据此推断历史 selection 的截断点。
        anchor, base_messages = await self._checkpointer.amaterialize_turn_anchor(
            latest.config,
            turn_id=target_turn_id,
            anchor_mode="before",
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
            latest.config,
            turn_id=target_turn_id,
            anchor_mode="before",
            frozen_anchor=anchor,
        )

        checkpoint = deepcopy(base.checkpoint)
        channel_values = checkpoint.get("channel_values")
        channel_versions = checkpoint.get("channel_versions")
        if not isinstance(channel_values, dict):
            raise TypeError("回退 checkpoint.channel_values 必须是 dict")
        if not isinstance(channel_versions, dict) or not isinstance(
            latest_versions, dict
        ):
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
        return sum(
            1
            for message in latest_messages[target_raw_index:]
            if self._is_visible_message(message)
        )

    @staticmethod
    def _message_index(messages: list[object], message_id: str) -> int:
        for index, message in enumerate(messages):
            if isinstance(message, BaseMessage):
                metadata = message.response_metadata or {}
            elif isinstance(message, Mapping):
                metadata = message.get("response_metadata") or {}
            else:
                continue
            if (
                isinstance(metadata, Mapping)
                and metadata.get("message_id") == message_id
            ):
                return index
        return -1

    @staticmethod
    def _is_visible_message(message: object) -> bool:
        if isinstance(message, HumanMessage):
            return True
        if isinstance(message, AIMessage):
            return not bool(message.tool_calls) and bool(str(message.content).strip())
        return False
