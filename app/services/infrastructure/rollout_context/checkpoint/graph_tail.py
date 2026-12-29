"""活动图只保留当前基准及其按 LangGraph 槽位排列的增量。"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING
from weakref import proxy

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
    get_checkpoint_metadata,
)

from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import require_current_execution_admission
from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
    ActiveSelection,
    ChannelRead,
    FrozenChannel,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessageWindow,
    message_snapshot,
    replay_message_values,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    canonical_message_anchor,
)
from app.services.infrastructure.rollout_context.checkpoint.message_commit.prepare import (
    MessageDelta,
)
from app.services.infrastructure.rollout_context.checkpoint.runtime.message_values import (
    validated_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    retained_bytes,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )
    from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
        ExecutionWrites,
    )


class GraphTail:
    def __init__(self, saver: RolloutCheckpointSaver, queue: ExecutionWrites) -> None:
        self._saver = saver
        # 写入窗口独占活动图。反向引用不能在执行结束后继续持有最后一次封存和消息。
        self._queue = proxy(queue)
        self._head: CheckpointTuple | None = None
        self.checkpoint_position = 0
        self._slots: dict[tuple[str, str, int], tuple[str, str, object]] = {}
        self._message_bytes = 0
        self._window_bytes = 0
        self._message_position = 0
        self._window: MessageWindow | None = None
        self._frozen_parent = False
        self._adopted_parent: str | None = None
        self._fresh_checkpoint: str | None = None

    @property
    def checkpoint_id(self) -> str | None:
        return self._head.checkpoint["id"] if self._head is not None else None

    @property
    def head(self) -> CheckpointTuple | None:
        # 并行任务每次只更新自己的槽。读取或推进图时才按路径生成有序快照。
        if self._head is None or not self._slots:
            return self._head
        return self._head._replace(pending_writes=[self._slots[key] for key in sorted(self._slots)])

    async def load(self, config: RunnableConfig) -> CheckpointTuple | None:
        # 冷恢复只读一次原 pending 槽位。公开的 CheckpointTuple 不带路径，不能用枚举下标推断。
        restore = ChannelRead()
        value, _ = await run_sync_shielded(self._saver._load_tuple, config, restore=restore)
        self.seed(value, restore.slots, private_prefix=restore.private_prefix)
        self._queue.selection.channel = restore.private_prefix
        self._frozen_parent = restore.exact
        return value

    def seed(
        self, value: CheckpointTuple | None, keys: Sequence[tuple[str, str, int]] = (),
        *, private_prefix: FrozenChannel | None = None,
    ) -> None:
        self.checkpoint_position = 0
        self._fresh_checkpoint = None
        memo = None
        if private_prefix is not None and value is not None:
            restored = validated_messages(value.checkpoint["channel_values"]["messages"])
            # 同次读取已核验前缀。写窗口只复制本轮尾部，不触碰公开图的延迟读取。
            suffix = restored[len(private_prefix.messages):]
            memo = {id(restored): [*private_prefix.messages, *deepcopy(suffix)]}
        head = deepcopy(value, memo)
        self._slots = dict(zip(keys, head.pending_writes, strict=True)) if head else {}
        self._head = head._replace(pending_writes=[]) if head else None
        messages = head.checkpoint["channel_values"].get("messages") if head else None
        body = validated_messages(messages) if messages is not None else []
        self._window = MessageWindow(list(body))
        # 最新投影可能包含冻结视图外的合法新增消息，首次提交仍需由 writer 对照选集。
        self._frozen_parent = False
        suffix = body[len(private_prefix.messages):] if private_prefix is not None else body
        self._message_bytes = retained_bytes(suffix) - sys.getsizeof(suffix)
        if private_prefix is not None:
            self._message_bytes += private_prefix.message_bytes
        self._window_bytes = 0
        self._message_position = 0

    def adopt(self, config: RunnableConfig, adopted: CheckpointTuple) -> None:
        # Pregel 在当前节点结束之前仍持有采用前的父 ID。只有这次提交能够跨过采用边界。
        self._adopted_parent = get_checkpoint_id(config)
        self.seed(adopted)
        self._queue.selection = ActiveSelection()

    async def refresh_selection(self) -> None:
        """窗口外的来源已提交时，等当前尾部结清，再让原选集查询核验通知资格和顺序。"""
        selection = self._queue.selection
        if selection.previous is not None and selection.origin is None:
            await self._queue.flush()
            self._queue.selection = ActiveSelection()

    def claim_fresh_checkpoint(self, checkpoint_id: str, execution_id: str) -> bool:
        """只有本次窗口刚接纳的检查点可免查旧派发。重试和冷恢复仍查原记录。"""
        previous = self._queue.selection.previous
        if not checkpoint_id or checkpoint_id != self._fresh_checkpoint:
            return False
        if previous is None:
            # 新 Turn 尚无本轮已采用的请求。只有沿已提交前驱启动的新图可用此证明。
            if self._queue.predecessor is None:
                return False
            admission = require_current_execution_admission(langgraph_thread_id=self._queue.owner[1])
            if admission.execution_id != execution_id or self._queue.predecessor.snapshot.execution_id == execution_id:
                return False
        elif previous.execution_id != execution_id:
            raise RuntimeError("模型请求的执行归属已变化")
        self._fresh_checkpoint = None
        return True

    def read(self, checkpoint_id: str | None) -> CheckpointTuple | None:
        self._queue.check()
        head = self.head
        if head is None or checkpoint_id not in (None, head.checkpoint["id"]):
            return None
        return deepcopy(head)

    def _delta(
        self, messages: Sequence[BaseMessage], previous: Sequence[BaseMessage], *, prefix: int, verified_append: bool,
    ) -> MessageDelta:
        groups = {}
        selection = self._queue.selection
        if selection.item_sequence is not None and prefix < len(messages):
            codec = self._saver._storage.storage._codec()
            resolve_model = codec.tool_message_model_call_resolver(messages)
            known = {message.id for message in previous} if prefix < len(previous) else set()
            for index in range(prefix, len(messages)):
                message = messages[index]
                if not (isinstance(message, ToolMessage) or isinstance(message, AIMessage) and message.tool_calls):
                    continue
                if message.id in known or canonical_message_anchor(message) is not None:
                    continue
                admission = require_current_execution_admission(langgraph_thread_id=self._queue.owner[1])
                message_id = codec.message_id(message, index)
                model = resolve_model(index) if isinstance(message, ToolMessage) else codec.model_call_id(message)
                group = tuple(codec.items_for_message(
                    message, item_sequence=1, message_id=message_id, turn_id=admission.turn_id,
                    execution_id=admission.execution_id, timestamp=utc_now_text(), model_call_id=model,
                ))
                if group[-1].item_id not in selection.known_items_by_id:
                    groups[message_id] = group
        return MessageDelta(prefix, groups, verified_append=verified_append and self._frozen_parent)

    async def put(
        self, config: RunnableConfig, checkpoint: Checkpoint,
        metadata: CheckpointMetadata, new_versions: ChannelVersions,
    ) -> RunnableConfig:
        parent = get_checkpoint_id(config)
        thread = self._queue.owner[1]
        target = checkpoint["id"]
        if not isinstance(target, str) or not target:
            raise ValueError("checkpoint 缺少字符串 id")
        parent_config = build_checkpoint_config(thread, checkpoint_id=parent)
        head = self.head
        if parent and parent == self._adopted_parent:
            # 压缩采用前的图可能带回完整旧消息。由原 writer 在锁内核实已发布的视图，
            # 只追加合法新增项，随后从该精确提交重新建立内存基准。
            frozen = deepcopy((checkpoint, get_checkpoint_metadata(config, metadata), new_versions))
            position = await self._queue.submit(
                partial(self._saver.put, parent_config, *frozen), retained=(parent_config, frozen),
            )
            await self._queue.flush(position)
            saved = build_checkpoint_config(thread, checkpoint_id=target)
            if await self.load(saved) is None:
                raise RuntimeError(f"压缩后的 checkpoint 不可读取: {target}")
            self._queue.selection = ActiveSelection()
            self._adopted_parent = None
            return saved
        if parent and (head is None or head.checkpoint["id"] != parent):
            raise RuntimeError(f"活动 checkpoint 父链不连续: {parent}")
        previous = head.checkpoint["channel_values"].get("messages") if parent else None
        base = self._window if parent and self._window is not None else MessageWindow([])
        # 官方周期快照可能再次传入整段历史。仅已核实相同的前缀复用当前窗口私有值。
        memo = {}
        prefix = 0
        if base and "messages" in checkpoint["channel_values"]:
            supplied = validated_messages(checkpoint["channel_values"]["messages"])
            for frozen, candidate in zip(base, supplied):
                if candidate != frozen:
                    break
                memo[id(candidate)] = frozen
                prefix += 1
        checkpoint, metadata, new_versions = deepcopy((
            checkpoint, get_checkpoint_metadata(config, metadata), new_versions,
        ), memo)
        values = checkpoint["channel_values"]
        current = values.get("messages")
        preview = None
        if current is None and "messages" in new_versions and parent:
            # 写入和即时读取使用同一冻结结果，后台不再读取父正文或逐项解码 pending writes。
            changes = [value for _, channel, value in head.pending_writes if channel == "messages"]
            preview = base.preview(changes)
            merged = preview if preview is not None else replay_message_values(list(base), changes)
            if preview is not None:
                prefix = len(base)
            else:
                # 同 ID 替换由官方 reducer 合并，复用其结果中未改动的前缀。
                for frozen, candidate in zip(base, merged):
                    if candidate is not frozen and candidate != frozen:
                        break
                    prefix += 1
            current = message_snapshot(merged)
            values["messages"] = current
        graph_only = parent is not None and current is None and "messages" not in new_versions
        delta = measured = before_transaction = inherited = None
        if graph_only and self._frozen_parent:
            delta = MessageDelta(len(base), {}, verified_append=True)
        if current is not None:
            body = validated_messages(current)
            appended = prefix == len(base)
            delta = self._delta(body, base, prefix=prefix, verified_append=preview is not None)
            before_transaction = partial(self._saver._observe_tool_results, body)
            # 前缀正文已在接纳时完整计量。按当前列表的实际长度加上新增成员，不递归重走旧图。
            suffix = body[delta.prefix:] if appended and delta.prefix else body
            size = retained_bytes(suffix) - sys.getsizeof(suffix)
            window, private = preview.retained_sizes() if preview is not None else (0, sys.getsizeof(body))
            if appended and delta.prefix:
                # 只转交前驱实际计入的容量。追加可能已扩容，完整快照则另有自己的列表。
                inherited = self._message_position, self._message_bytes + (self._window_bytes if preview is not None else 0)
                size += self._message_bytes
            measured = body, size + window + private
        operation = partial(self._saver._put_checkpoint, parent_config, checkpoint, metadata, new_versions, delta=delta)

        def accept() -> None:
            if delta and delta.groups:
                self._queue.selection.append(tuple(item for group in delta.groups.values() for item in group))
            if delta is not None and delta.prefix < len(base):
                # 旧消息没有完整继承，下一次准备需等原检查点提交后重新核实选集。
                self._queue.selection.origin = None

        position = await self._queue.submit(
            operation, retained=(parent_config, checkpoint, metadata, new_versions, delta),
            metadata_only=graph_only, on_accepted=accept, measured=measured, inherited=inherited,
            before_transaction=before_transaction,
        )
        self.checkpoint_position = position
        if measured is not None:
            self._message_bytes = size
            self._window_bytes = window
            self._message_position = position
            self._window = preview.publish() if preview is not None else MessageWindow(list(body))
            self._frozen_parent = True
        if current is None and previous is not None:
            checkpoint = {**checkpoint, "channel_values": {**values, "messages": previous}}
        self._adopted_parent = None
        self._slots.clear()
        self._fresh_checkpoint = target
        self._head = CheckpointTuple(
            config=build_checkpoint_config(thread, checkpoint_id=target), checkpoint=checkpoint, metadata=metadata,
            parent_config=parent_config if parent else None, pending_writes=[],
        )
        return build_checkpoint_config(thread, checkpoint_id=target)

    async def put_writes(
        self, checkpoint_id: str, writes: Sequence[tuple[str, object]], task_id: str, task_path: str,
    ) -> None:
        config = build_checkpoint_config(self._queue.owner[1], checkpoint_id=checkpoint_id)
        frozen = deepcopy(self._saver._pending_values(writes, task_id, task_path))
        await self._queue.submit(
            partial(self._saver._put_writes, config, frozen, task_id, task_path),
            retained=(config, frozen, task_id, task_path), metadata_only=True,
        )
        if self.checkpoint_id != checkpoint_id:
            return
        for index, (channel, value) in enumerate(frozen):
            slot = (task_path, task_id, WRITES_IDX_MAP.get(channel, index))
            self._slots[slot] = task_id, channel, value
