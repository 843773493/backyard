"""Saver 到 storage replay port 的专责适配。"""

from __future__ import annotations

from dataclasses import replace
from typing import Literal

from langchain_core.messages import AIMessage, BaseMessage

from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReplayTarget,
    RolloutTurnAnchor,
)
from app.services.mapping.message_content import is_user_visible_message


class ContextReplayMixin:
    """把显式 replay 暴露为 Saver port，不拥有 Turn 持久化事实。"""

    def read_replay_target(
        self, session_id: str, thread_id: str, target_id: str, *, target_kind: Literal["message", "turn"],
        require_assistant_reply: bool = False,
    ) -> tuple[RolloutReplayTarget, BaseMessage] | None:
        try:
            snapshot = self._context_reader.open_snapshot(session_id, thread_id, "")
        except RolloutNotMaterializedError:
            return None
        with snapshot:
            checkpoints = self._storage.checkpoints
            resolved = checkpoints.resolve_replay_target(
                snapshot, target_id, target_kind=target_kind, require_assistant_reply=require_assistant_reply,
            )
            if resolved is None:
                return None
            target, unresolved, possible_replies = resolved
            value, *receipt_values = checkpoints._read_messages(
                session_id, thread_id, "", (target.message_sequence, *unresolved), connection=snapshot.connection,
            )
            codec = self._storage.storage._codec()
            message = codec.from_dict(value)
            if not isinstance(message, BaseMessage):
                raise TypeError("Replay 目标缺少 canonical message")
            receipt_members = [item for item in map(codec.from_dict, receipt_values) if isinstance(item, AIMessage)]
            if receipt_members:
                # 截断的空白预览或无效工具调用包装不能证明原 content 是否非空。
                extra_count = sum(
                    not item.tool_calls and bool(str(item.content).strip()) for item in receipt_members
                )
                target = replace(target, removed_message_count=target.removed_message_count + extra_count)
            if require_assistant_reply and target.is_latest_user and not target.has_assistant_reply:
                # Provider 文本索引可能省略历史可显示的结构化块；只核对同一快照中的候选。
                has_reply = any(map(is_user_visible_message, receipt_members)) or any(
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
