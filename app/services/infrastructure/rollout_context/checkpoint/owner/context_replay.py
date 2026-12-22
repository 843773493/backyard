"""Saver 到 storage replay port 的专责适配。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from langchain_core.messages import AIMessage, BaseMessage
from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata

from app.core.checkpoint_config import build_checkpoint_config
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReplayTarget,
    RolloutTurnAnchor,
)
from app.services.mapping.message_content import is_user_visible_message


@dataclass(frozen=True, slots=True)
class TurnReplacement:
    anchor: RolloutTurnAnchor
    checkpoint: Checkpoint
    metadata: CheckpointMetadata
    new_versions: ChannelVersions


def replacement_checkpoint_id(operation_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"backyard:turn-replacement:{operation_id}"))


class ContextReplayMixin:
    """把显式 replay 暴露为 Saver port，不拥有 Turn 持久化事实。"""

    def read_replaced_message_id(self, session_id: str, thread_id: str, operation_id: str) -> str:
        with self._context_reader.open_snapshot(session_id, thread_id, "") as snapshot:
            header = self._context_reader.latest_checkpoint(snapshot, replacement_checkpoint_id(operation_id))
            if header is not None and isinstance(replaced := self._decode_metadata(header).get("replaced_message_id"), str):
                return replaced
        raise RuntimeError("回退接收回执缺少同事务的原消息身份")

    def read_replay_target(
        self, session_id: str, thread_id: str, target_id: str, *, target_kind: Literal["message", "turn"],
        require_latest_user: bool = False, require_assistant_reply: bool = False,
        require_failed_execution: bool = False,
    ) -> tuple[RolloutReplayTarget, BaseMessage] | None:
        try:
            snapshot = self._context_reader.open_snapshot(session_id, thread_id, "")
        except RolloutNotMaterializedError:
            return None
        with snapshot:
            checkpoints = self._storage.checkpoints
            resolved = checkpoints.resolve_replay_target(
                snapshot, target_id, target_kind=target_kind, require_latest_user=require_latest_user,
                require_assistant_reply=require_assistant_reply, require_failed_execution=require_failed_execution,
            )
            if resolved is None:
                return None
            target, possible_replies = resolved
            value, = checkpoints._read_messages(
                session_id, thread_id, "", (target.message_sequence,), connection=snapshot.connection,
            )
            codec = self._storage.storage._codec()
            message = codec.from_dict(value)
            if not isinstance(message, BaseMessage):
                raise TypeError("Replay 目标缺少 canonical message")
            if possible_replies:
                # Provider 文本索引可能省略历史可显示的结构化块；只核对同一快照中的候选。
                has_reply = any(
                    isinstance(item, AIMessage) and is_user_visible_message(item)
                    for item in map(codec.from_dict, checkpoints._read_messages(
                        session_id, thread_id, "", possible_replies, connection=snapshot.connection,
                    ))
                )
                target = replace(target, has_assistant_reply=has_reply)
            return target, message

    def read_replay_prefix(self, session_id: str, thread_id: str, anchor: RolloutTurnAnchor) -> list[BaseMessage]:
        with self._context_reader.open_snapshot(session_id, thread_id, "") as snapshot:
            if (snapshot.manifest.history_view_revision != anchor.history_view_revision
                    or self._storage.checkpoints.active_view_id(snapshot) != anchor.active_view_id):
                raise ValueError("replay-source-conflict: 读取后 active view 或源范围已变化")
            return self._context_reader.read_turn_anchor_messages(snapshot, anchor)

    def write_turn_replacement(
        self, owner: MutationIntentOwner, replacement: TurnReplacement, connection: sqlite3.Connection,
    ) -> None:
        anchor = replacement.anchor
        with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
            self._storage.checkpoints.create_context_boundary(
                thread_id=owner.thread_id, checkpoint_ns="", boundary="rewind",
                source_checkpoint_id=None, source_anchor=None, source_turn_id=anchor.turn_id,
                anchor_mode="before", frozen_anchor=anchor, writer_connection=connection,
                consume_epoch_intent=self.consume_mutation_intent,
            )
            self._put_checkpoint(
                build_checkpoint_config(owner.thread_id, checkpoint_id=anchor.checkpoint_id),
                replacement.checkpoint, replacement.metadata, replacement.new_versions,
                writer_connection=connection,
            )

    def replay_as_new_turn(
        self,
        session_id: str,
        *,
        thread_id: str,
        source_turn_id: str,
        checkpoint_ns: str = "",
        branch_id: str | None = None,
        acceptance_idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """显式创建新 Turn 的 replay；不复用 source Turn/root。"""
        return self._storage.executions.replay_as_new_turn(
            session_id,
            thread_id,
            source_turn_id=source_turn_id,
            checkpoint_ns=checkpoint_ns,
            branch_id=branch_id,
            acceptance_idempotency_key=acceptance_idempotency_key,
        )


__all__ = ["ContextReplayMixin"]
