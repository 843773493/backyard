"""在同一父快照中准备 messages 基准、冻结选集和当前增量。"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import nullcontext
from typing import TYPE_CHECKING, Literal

from langchain_core.messages import BaseMessage
from langgraph.checkpoint.serde.types import _DeltaSnapshot

from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessageWindow,
    replay_message_values,
)

if TYPE_CHECKING:
    from app.domain.itemized.mutation_intents import MutationIntentOwner
    from app.services.infrastructure.rollout_context.checkpoint.durable.store import (
        RolloutCheckpointStore,
    )
    from app.services.infrastructure.rollout_context.checkpoint.reader import (
        RolloutContextReader,
    )

MessagesState = Literal["view", "delta", "snapshot"]


def validated_messages(candidate: object) -> list[BaseMessage] | MessageWindow:
    messages = candidate.value if isinstance(candidate, _DeltaSnapshot) else candidate
    if isinstance(messages, MessageWindow):
        return messages
    if not isinstance(messages, list) or not all(isinstance(message, BaseMessage) for message in messages):
        raise TypeError("checkpoint messages 必须是 LangChain BaseMessage 列表")
    return messages


def prepare_message_values(
    reader: RolloutContextReader, checkpoints: RolloutCheckpointStore, *,
    owner: MutationIntentOwner, checkpoint_ns: str, parent_checkpoint_id: str | None,
    supplied: list[BaseMessage] | MessageWindow | None, is_snapshot: bool,
    versions: Mapping[str, object], new_versions: Mapping[str, object],
    metadata: Mapping[str, object],
    writer_connection: sqlite3.Connection | None = None,
) -> tuple[list[BaseMessage] | MessageWindow | None, MessagesState, dict[str, str], str | None]:
    has_parent = isinstance(parent_checkpoint_id, str) and bool(parent_checkpoint_id)
    with (
        reader.checkpoint_snapshot(owner.session_id, owner.thread_id, checkpoint_ns)
        if has_parent and writer_connection is None else nullcontext()
    ) as snapshot:
        connection = snapshot.connection if snapshot is not None else writer_connection
        index = checkpoints.latest_checkpoint(
            owner.session_id, owner.thread_id, checkpoint_ns, parent_checkpoint_id,
            snapshot=snapshot, writer_connection=writer_connection,
        ) if has_parent and connection is not None else None
        parent_versions: dict[str, str] = {}
        parent_delta = False
        if index is not None:
            parent_versions, _, parent_state = checkpoints.checkpoint_versions(connection, index.checkpoint_id)
            parent_delta = parent_state == "snapshot" or (
                parent_state == "delta" and "messages" in parent_versions
            )
        elif isinstance(parent_checkpoint_id, str) and supplied is not None:
            # 首个完整基准可独立建立根；省略值不能掩盖已引用父链的丢失。
            parent_checkpoint_id = None
        elif parent_checkpoint_id:
            raise RuntimeError(f"父 checkpoint 不可读取: {parent_checkpoint_id}")

        counters = metadata.get("counters_since_delta_snapshot", {})
        if not isinstance(counters, Mapping):
            raise TypeError("checkpoint Delta counters 必须是 mapping")
        delta = is_snapshot or "messages" in counters or parent_delta
        state: MessagesState = "snapshot" if delta and supplied is not None else "delta" if delta else "view"
        if supplied is not None:
            return supplied, state, parent_versions, parent_checkpoint_id
        elif index is not None:
            if not delta or "messages" not in new_versions:
                # 写事务统一核对父指针，仅在真正重放增量时读取父正文。
                return None, state, parent_versions, parent_checkpoint_id
            # 完整冻结选集作为父状态，本次 put 只应用父 checkpoint 自己的增量。
            current = checkpoints.checkpoint_values(
                owner.session_id, owner.thread_id, checkpoint_ns, index,
                snapshot=snapshot, writer_connection=writer_connection,
                requested_channels=frozenset({"messages"}),
            )["messages"]
            writes = checkpoints.pending_writes(
                owner.session_id, owner.thread_id, checkpoint_ns, index.checkpoint_id,
                snapshot=snapshot, requested_channels=frozenset({"messages"}),
            )
            current = replay_message_values(current, [value for _, _, value in writes])
        else:
            if delta and "messages" in versions:
                raise RuntimeError("messages Delta 缺少已引用的父 checkpoint 或基准")
            current = []
    return validated_messages(current), state, parent_versions, parent_checkpoint_id
