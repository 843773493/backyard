"""官方消息 Delta channel 的输入归一与 checkpoint 恢复合同。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from itertools import chain, islice
from sys import getsizeof

from langchain_core.messages import (
    AnyMessage,
    BaseMessage,
    BaseMessageChunk,
    RemoveMessage,
    convert_to_messages,
    message_chunk_to_message,
)
from langgraph.channels import DeltaChannel
from langgraph.channels.binop import _get_overwrite
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, PendingWrite
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.graph.message import _messages_delta_reducer, add_messages
from langgraph.pregel._checkpoint import (
    achannels_from_checkpoint,
    channels_from_checkpoint,
)
from langgraph.pregel._messages import ensure_message_ids


def _messages(value: object, *, require_ids: bool = True) -> list[AnyMessage]:
    values = value if isinstance(value, list) else [value]
    result = [
        message_chunk_to_message(message) if isinstance(message, BaseMessageChunk) else message
        for message in convert_to_messages(values)
    ]
    if require_ids and any(not isinstance(message.id, str) or not message.id for message in result):
        raise ValueError("messages Delta 写入必须在持久化前取得稳定 ID")
    return result


def replay_message_values(
    state: list[AnyMessage], writes: Sequence[object], *, require_ids: bool = True,
) -> list[AnyMessage]:
    """补齐 add_messages 的控制输入合同，正文合并仍由官方 reducer 完成。

    上游 DeltaChannel 保留 exact reducer identity，ensure_message_ids 会在
    持久化 writes 前处理所有 message-like。这里只规范 chunk、清空与删除，
    不生成恢复时变化的 UUID，也不另写消息合并算法。
    """
    base = state
    start = 0
    for index, value in enumerate(writes):
        overwrite, content = _get_overwrite(value)
        if overwrite:
            base = [] if content is None else _messages(content, require_ids=require_ids)
            start = index + 1
    batches: list[list[AnyMessage]] = []
    for value in writes[start:]:
        batch = _messages(value, require_ids=require_ids)
        if any(isinstance(message, RemoveMessage) for message in batch):
            # 删除再添加同 ID 的位置、重复删除与清空边界由官方 add_messages 决定。
            folded = _messages_delta_reducer(base, batches)
            unidentified = [
                message for message in chain(folded, batch) if message.id is None
            ]
            base = add_messages(folded, batch)
            # fresh read 的原生输入尚未由 put_writes 规范；不能暴露临时转换对象的 UUID。
            for message in unidentified:
                message.id = None
            batches = []
        else:
            batches.append(batch)
    return _messages_delta_reducer(base, batches)


class MessageWindow(Sequence[BaseMessage]):
    """固定可见边界，共享只追加的消息数组。条件边的试读不发布新成员。"""

    __slots__ = ("_candidates", "_frozen", "_ids", "_rows", "_stop", "_tail")

    def __init__(
        self, rows: list[BaseMessage], ids: set[str | None] | None = None, tail: Sequence[BaseMessage] = (),
        *, frozen: tuple[BaseMessage, ...] = (), candidates: set[int] | None = None,
    ) -> None:
        self._frozen = frozen
        self._candidates = candidates
        self._rows = rows
        self._stop = len(rows)
        self._ids = {message.id for message in rows} if ids is None else ids
        self._tail = tail

    def __len__(self):
        return self._stop + len(self._tail)

    def __iter__(self):
        if self._frozen:
            return (self[i] for i in range(len(self)))
        return chain(islice(self._rows, self._stop), self._tail)

    def matching(self, message_id: str) -> list[BaseMessage]:
        # 核对整段的唯一性，只向收尾调用方公开匹配的独立消息。
        return [self[i] for i, row in enumerate(chain(islice(self._rows, self._stop), self._tail))
                if row.id == message_id]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (list, MessageWindow)):
            return NotImplemented
        return len(self) == len(other) and all(a is b or a == b for a, b in zip(self, other, strict=True))

    def __getitem__(self, index):
        position = range(len(self))[index]
        if isinstance(position, range):
            return [self[i] for i in position]
        if position >= self._stop:
            return self._tail[position - self._stop]
        # 图、试读和发布共享本次执行独有的数组。首次读取才脱离 Saver 私有前缀。
        if position < len(self._frozen) and self._rows[position] is self._frozen[position]:
            self._rows[position] = deepcopy(self._rows[position])
            if self._candidates is not None:
                self._candidates.add(position)
        return self._rows[position]

    def middleware_inputs(self) -> Sequence[BaseMessage]:
        # 用于内部结构验证和长输入转存检查。已公开的旧消息可能被节点改写，
        # 须与冻结时带标记的成员、本轮增量和真实末条消息一同交回中间件。
        if self._candidates is None or not self._frozen:
            return self
        start = min(len(self._frozen), len(self) - 1)
        previous = [self[i] for i in sorted(self._candidates) if i < start]
        return previous + self[start:]

    def retained_sizes(self) -> tuple[int, int]:
        # 消息和 ID 字符串已按正文计量。列表和索引随追加共享，尾部容器与可见边界独占。
        return getsizeof(self._ids) + getsizeof(self._rows), getsizeof(self) + getsizeof(self._tail) + getsizeof(self._stop)

    def __deepcopy__(self, memo):
        # 公共快照和持久基准仍交付原生列表，不带后续成员或索引。
        return deepcopy(list(self), memo)

    def preview(self, writes: Sequence[object], *, freeze_ids: bool = False) -> MessageWindow | None:
        if self._tail or self._stop != len(self._rows) or None in self._ids or "" in self._ids or len(self._ids) != self._stop:
            return None
        added = set()
        for write in writes:
            for message in write if isinstance(write, list) else [write]:
                if not isinstance(message, BaseMessage) or isinstance(message, (RemoveMessage, BaseMessageChunk)):
                    return None
                key = message.id
                if not isinstance(key, str) or not key or key in self._ids or key in added:
                    return None
                added.add(key)
        # 已证实不触及前缀，仍交官方 reducer 处理当前写入。
        tail = _messages_delta_reducer([], list(writes))
        if freeze_ids:
            # 图节点仍持有其可变输出，不能让它随后改写已进入索引的 ID。Saver 已独立冻结写入。
            tail = [message.model_copy() for message in tail]
        return MessageWindow(self._rows, self._ids, tail, frozen=self._frozen, candidates=self._candidates)

    def publish(self) -> MessageWindow:
        if len(self._rows) != self._stop:
            raise RuntimeError("图消息追加前驱已变化")
        self._rows.extend(self._tail)
        self._ids.update(message.id for message in self._tail)
        return MessageWindow(self._rows, self._ids, frozen=self._frozen, candidates=self._candidates)


class MessagesDeltaChannel(DeltaChannel[list[AnyMessage]]):
    """使用官方基准、计数和重放协议，保留产品既有消息输入语义。"""

    def __init__(
        self, reducer: Callable = _messages_delta_reducer, typ: type = list,
        *, snapshot_frequency: int = 1000,
    ) -> None:
        if reducer is not _messages_delta_reducer:
            raise ValueError("messages Delta 必须使用官方消息 reducer")
        super().__init__(reducer, typ, snapshot_frequency=snapshot_frequency)
        self._preview = False

    def copy(self):
        # LangGraph local_read(fresh=True) 复制通道后叠加当前节点的写入。
        channel = self.from_checkpoint(self.value) if isinstance(self.value, MessageWindow) else super().copy()
        channel._preview = True
        return channel

    def update(self, values: Sequence[object]) -> bool:
        if not values:
            return False
        # 条件边的 fresh read 先于 put_writes；在此规范原消息对象，后续持久化复用同一 ID。
        # 冷重放只经过 replay_writes，仍拒绝无 ID 的已存写入。
        writes = [
            ("messages", message)
            for value in values
            for overwrite, replacement in [_get_overwrite(value)]
            for content in [replacement if overwrite else value]
            for message in (content if isinstance(content, (list, tuple)) else [content])
            if isinstance(message, BaseMessage)
        ]
        # 原生 dict/tuple 的转换由 put_writes 持有的写列表完成；预览不生成无法回写的 UUID。
        ensure_message_ids({"messages": self}, writes)
        overwrites = [value for value in values if _get_overwrite(value)[0]]
        if overwrites:
            # 同一 superstep 多次 Overwrite 仍由官方实现拒绝。
            changed = super().update(values)
            self.value = [] if self.value is None else _messages(self.value, require_ids=False)
            return changed
        base = self.get() if self.is_available() else []
        if isinstance(base, MessageWindow):
            window = base
        else:
            # 旧批次或显式覆盖后的第一次追加重新建立身份索引，普通步骤只冻结增量。
            window = MessageWindow([message.model_copy() for message in _messages(base, require_ids=False)])
        preview = window.preview(values, freeze_ids=True)
        if preview is None:
            self.value = replay_message_values(list(base), values, require_ids=False)
        else:
            self.value = preview if self._preview else preview.publish()
        return True

    def replay_writes(self, writes: Sequence[PendingWrite]) -> None:
        self.value = replay_message_values(self.get(), [value for _, _, value in writes])


def checkpoint_messages(saver: BaseCheckpointSaver, checkpoint: CheckpointTuple) -> list[AnyMessage] | MessageWindow:
    """业务读取和官方图共用基准/增量恢复，不能将省略值误读为空列表。"""
    channels, _ = channels_from_checkpoint(
        {"messages": MessagesDeltaChannel()}, checkpoint.checkpoint,
        saver=saver, config=checkpoint.config,
    )
    return channels["messages"].get()


async def acheckpoint_messages(saver: BaseCheckpointSaver, checkpoint: CheckpointTuple) -> list[AnyMessage] | MessageWindow:
    channels, _ = await achannels_from_checkpoint(
        {"messages": MessagesDeltaChannel()}, checkpoint.checkpoint,
        saver=saver, config=checkpoint.config,
    )
    return channels["messages"].get()


def message_snapshot_metadata(metadata: Mapping[str, object]) -> dict[str, object]:
    """手动完整基准重置 messages 计数，保留其它 Delta 通道的恢复期限。"""
    counters = metadata.get("counters_since_delta_snapshot", {})
    if not isinstance(counters, Mapping):
        raise TypeError("checkpoint Delta counters 必须是 mapping")
    return {**metadata, "counters_since_delta_snapshot": {
        channel: value for channel, value in counters.items() if channel != "messages"
    }}


def message_snapshot(messages: list[AnyMessage] | MessageWindow) -> _DeltaSnapshot:
    """隔离框架基准封装，手动写入方仍只处理完整消息列表。"""
    return _DeltaSnapshot(messages)
