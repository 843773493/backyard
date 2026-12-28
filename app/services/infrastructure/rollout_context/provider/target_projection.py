"""已采用的冻结协议消息块。既不保留 SDK 对象，也不持有请求参数或派发身份。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import cache
from sys import getsizeof
from threading import RLock
from weakref import ref

from langchain_core.messages import BaseMessage

from app.agents.providers.request_budget import ProjectedInputSize
from app.agents.providers.wire_finalize import (
    ChatWireProfile,
    ProjectedHistory,
    ResponsesWireProfile,
    project_responses_items,
)
from app.domain.context_compaction import InputTokenEstimate
from app.domain.itemized.hashing import (
    continues_frozen_history,
    copy_json_value,
    extend_frozen_history,
    freeze_item_value,
    frozen_history_offset,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    retained_bytes,
)

# 每个活动执行的两个目标共享 16 MiB；连同仍被引用的图片、工具定义和消息正文一起计量。
PROJECTION_BYTE_LIMIT = 16 * 1024 * 1024
Profile = ChatWireProfile | ResponsesWireProfile


def _target(profile: Profile) -> tuple[object, ...]:
    # 模型路由、凭据和外层参数仍在派发前核实。这里只记真正参与历史转换的依赖。
    return (
        type(profile), profile.custom_llm_provider, profile.provider_id, profile.model_source,
        profile.replay_capabilities(), profile.image_input_replay,
        isinstance(profile, ChatWireProfile) and profile.audio_input_replay,
    )


@cache
def _frozen_message_type(source: type[BaseMessage]) -> type[BaseMessage]:
    """保持 LangChain 消息种类和字段。追踪、媒体归一化等通过 model_copy 取得可写外壳。"""
    class FrozenMessage(source, frozen=True):
        @property
        def model_fields_set(self) -> set[str]:
            # Pydantic 的 exclude_unset 依赖内部可变 set，读取方只能修改自己的副本。
            return super().model_fields_set.copy()

        def __copy__(self):
            return source.model_construct(_fields_set=self.model_fields_set, **vars(self), **(self.model_extra or {}))

        def __deepcopy__(self, memo=None):
            # BaseMessage.model_copy(deep=True, update=...) 还会写入副本，不能返回冻结字典。
            return source.model_construct(
                _fields_set=self.model_fields_set,
                **copy_json_value(vars(self)), **copy_json_value(self.model_extra or {}),
            )

        def __eq__(self, other):
            if type(other) is source:
                return self.__copy__() == other
            return super().__eq__(other)

    return FrozenMessage


class _FrozenFields(set[str]):
    """Pydantic 的 exclude_unset 要求真实 set，不能用 frozenset。"""

    __slots__ = ()

    def _reject(self, *args, **kwargs):
        raise TypeError("已冻结的消息字段不可修改")

    __init__ = _reject
    __iand__ = __ior__ = __isub__ = __ixor__ = add = clear = discard = pop = remove = update = _reject
    difference_update = intersection_update = symmetric_difference_update = _reject


def _freeze_messages(messages: list[BaseMessage]) -> tuple[BaseMessage, ...]:
    # 本批共享只读字段集和模型来源。只有已采用的冻结块可随已提交前缀移交。
    fields: dict[frozenset[str], _FrozenFields] = {}
    last_source_key = last_source = None
    records = []
    for message in messages:
        key = frozenset(message.model_fields_set)
        if key not in fields:
            fields[key] = set.__new__(_FrozenFields)
            set.update(fields[key], key)
        frozen = _frozen_message_type(type(message)).model_construct(
            _fields_set=fields[key], **vars(message), **(message.model_extra or {}),
        )
        values = vars(frozen)
        metadata = frozen.response_metadata
        source = metadata.get("model_source")
        if isinstance(source, dict) and all(type(value) is str for value in source.values()):
            source_key = tuple(source.items())
            if last_source_key != source_key:
                last_source_key = source_key
                last_source = freeze_item_value(source)
            values["response_metadata"] = {**metadata, "model_source": last_source}
        object.__setattr__(frozen, "__dict__", freeze_item_value(values))
        if frozen.model_extra is not None:
            object.__setattr__(frozen, "__pydantic_extra__", freeze_item_value(frozen.model_extra))
        records.append(frozen)
    return tuple(records)


@dataclass(frozen=True, slots=True)
class ProjectionPrefix:
    target: tuple[object, ...]
    frame_count: int
    selection_count: int
    messages: tuple[BaseMessage, ...]
    inputs: list[dict]
    history: ProjectedHistory
    sources: list[dict]
    tools: list[dict]
    losses: tuple[str, ...]
    omitted: frozenset[str]
    size: int
    # 只保留直接前驱的标记，不延长整份旧投影的生命周期。
    predecessor: object | None = field(compare=False, repr=False)
    position: object = field(default_factory=object, compare=False, repr=False)
    input_size: ProjectedInputSize | None = None

    def estimate(
        self, wire: Mapping[str, object], previous: ProjectionPrefix | None,
    ) -> tuple[ProjectionPrefix, InputTokenEstimate | None]:
        field = "input" if self.target[0] is ResponsesWireProfile else "messages"
        offset = frozen_history_offset(self.history.items, wire.get(field))
        tools_match = wire.get("tools") is self.tools or (not self.tools and "tools" not in wire)
        if offset is None or not tools_match:
            return self, None
        prior = None
        start = 0
        if (previous is not None and previous.input_size is not None and self.predecessor is previous.position
                and self.tools is previous.tools and continues_frozen_history(previous.history.items, self.history.items)):
            start, prior = len(previous.history.items), previous.input_size
        size, estimate = ProjectedInputSize.measure(wire, field=field, offset=offset, previous=prior, start=start)
        return replace(self, input_size=size, size=self.size + retained_bytes(size)), estimate

    @classmethod
    def extend(
        cls, profile: Profile, previous: ProjectionPrefix | None, *,
        frame_count: int, selection_count: int, messages: list[BaseMessage], inputs: list[dict],
        sources: list[dict], tools: list[dict], losses: tuple[str, ...], omitted: set[str],
    ) -> ProjectionPrefix:
        """只冻结和计量新增块。旧块只传递引用，不把整个旧投影串成保留链。"""
        target = _target(profile)
        if previous is not None and (
            previous.target != target or frame_count < previous.frame_count or selection_count < previous.selection_count
        ):
            raise ValueError("目标或选集范围与投影前驱不一致")
        records = _freeze_messages(messages)
        wire = tuple(map(freeze_item_value, inputs))
        # 原生诊断保留完整 reasoning 和 system。发送视图仅替换实际变化的元素。
        responses = isinstance(profile, ResponsesWireProfile)
        projected = project_responses_items(wire, custom_llm_provider=profile.custom_llm_provider) if responses else wire
        history = ProjectedHistory(projected, previous.history if previous else None)
        # 原生诊断直接引用冻结数组。只要前驱和本批都未改写元素，就与发送历史共用一份。
        raw = history.items
        if responses and (
            (previous is not None and previous.inputs is not previous.history.items)
            or any(a is not b for a, b in zip(wire, projected, strict=True))
        ):
            raw = extend_frozen_history(previous.inputs if previous else None, wire)
        refs = extend_frozen_history(previous.sources if previous else None, sources)
        definitions = previous.tools if previous else freeze_item_value(tools)
        missing = frozenset(omitted)
        size = 0
        if previous is not None:
            # 计入实际数组扩容，增量内共享的正文只计一次。空追加不得再次收取固定容器开销。
            size = previous.size + getsizeof(history.items) - getsizeof(previous.history.items)
            size += getsizeof(refs) - getsizeof(previous.sources)
            if raw is not history.items:
                size += getsizeof(raw) - (getsizeof(previous.inputs) if previous.inputs is not previous.history.items else 0)
            if previous.input_size is not None:
                size -= retained_bytes(previous.input_size)
            if records or wire or sources or losses or missing - previous.omitted:
                delta = history.items[len(previous.history.items):]
                source_delta = refs[len(previous.sources):]
                size += retained_bytes((records, wire if raw is not history.items else (), delta, source_delta, losses, missing))
                size -= getsizeof(delta) + getsizeof(source_delta)
            records = previous.messages + records
            losses = previous.losses + losses
            missing |= previous.omitted
        result = cls(target, frame_count, selection_count, records, raw, history,
                     refs, definitions, losses, missing, size, previous.position if previous is not None else None)
        if previous is not None:
            return result
        # 首次计入目标索引、投影对象和两个数组位置标记；后续仅计上面的增量。
        size = retained_bytes({target: _Entry(result, None)}) + 2 * getsizeof(object())
        return replace(result, size=size)


@dataclass(frozen=True, slots=True)
class _EncodedPrefix:
    adapter: tuple[str, ...]
    frame_count: int
    selection_count: int
    end: int
    blocks: tuple[bytes, ...]
    payload_bytes: int

    @property
    def size(self) -> int:
        return self.payload_bytes + getsizeof(self) + getsizeof(self.blocks) + 4 * getsizeof(0)


@dataclass(slots=True)
class _Entry:
    prefix: ProjectionPrefix
    encoded: _EncodedPrefix | None


@dataclass(slots=True, repr=False)
class EncodingAttempt:
    """只借用已编码的不可变元素。正文拼接和 SDK 参数均留在单次发送内。"""

    _owner: ref[TargetProjections]
    _generation: int
    _adapter: tuple[str, ...]
    _end: int
    _previous: _EncodedPrefix | None
    _is_current: Callable[[], bool]

    @property
    def offset(self) -> int:
        previous = self._previous
        if self._generation < 0:
            raise RuntimeError("模型请求的编码尝试已结束")
        return previous.end if previous else 0

    @property
    def blocks(self) -> tuple[bytes, ...]:
        previous = self._previous
        return previous.blocks if previous else ()

    def borrow_blocks(self) -> tuple[bytes, ...]:
        """工作线程可能在取消后才进入编码，不能把已释放的引用解释成空前缀。"""
        blocks = self.blocks
        if self._generation < 0:
            raise RuntimeError("模型请求的编码尝试已结束")
        return blocks

    def publish(self, block: bytes) -> bool:
        """最终正文已完整构造。缓存未采用不改变本次发送的内容或结果。"""
        owner = self._owner()
        if owner is None:
            return False
        return owner._publish_encoding(self, block)

    def close(self) -> None:
        self._generation = -1
        self._previous = None


class TargetProjections:
    def __init__(self) -> None:
        self._entries: dict[tuple[object, ...], _Entry] = {}
        self._generation = 0
        # SDK 的最终编码可以发生在工作线程，和选集采用及取消互斥。
        self._lock = RLock()

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def retained_bytes(self) -> int:
        with self._lock:
            return sum(entry.prefix.size for entry in self._entries.values()) + self.encoded_bytes

    @property
    def encoded_bytes(self) -> int:
        with self._lock:
            return sum(entry.encoded.size for entry in self._entries.values() if entry.encoded is not None)

    def lookup(self, profile: Profile) -> ProjectionPrefix | None:
        with self._lock:
            entry = self._entries.get(_target(profile))
            return entry.prefix if entry is not None else None

    def publish(self, prefix: ProjectionPrefix) -> None:
        """只有选集采用后才更新投影进度，失败的准备不会覆盖已采用的目标。"""
        with self._lock:
            self._generation += 1
            old = self._entries.pop(prefix.target, None)
            encoded = old.encoded if old is not None and prefix.predecessor is old.prefix.position else None
            if encoded is not None and prefix.size + encoded.size > PROJECTION_BYTE_LIMIT:
                encoded = None
            self._entries[prefix.target] = _Entry(prefix, encoded)
            self._trim()

    def begin_encoding(
        self, adapter: tuple[str, ...], end: int, *, is_current: Callable[[], bool],
    ) -> EncodingAttempt | None:
        """选集每次只采用一个目标。切回时仅沿该目标连续的业务前驱恢复其数组边界。"""
        with self._lock:
            if not self._entries or not is_current():
                return None
            self._generation += 1
            entry = next(reversed(self._entries.values()))
            previous = entry.encoded
            if previous is not None and (
                previous.adapter != adapter or previous.end > end
                or previous.frame_count > entry.prefix.frame_count
                or previous.selection_count > entry.prefix.selection_count
            ):
                previous = None
            return EncodingAttempt(ref(self), self._generation, adapter, end, previous, is_current)

    def _publish_encoding(self, attempt: EncodingAttempt, block: bytes) -> bool:
        with self._lock:
            previous = attempt._previous
            if attempt._generation != self._generation or not attempt._is_current():
                return False
            self._generation += 1
            entry = next(reversed(self._entries.values()))
            if type(block) is not bytes:
                raise TypeError("编码投影只接受不可变字节")
            if bool(block) != (attempt._end > (previous.end if previous else 0)):
                raise ValueError("编码增量与采用的协议数组边界不一致")
            blocks = previous.blocks if previous else ()
            size = previous.payload_bytes if previous else retained_bytes(attempt._adapter)
            if block:
                blocks += (block,)
                size += getsizeof(block)
            prefix = entry.prefix
            encoded = _EncodedPrefix(
                attempt._adapter, prefix.frame_count, prefix.selection_count, attempt._end, blocks, size,
            )
            if prefix.size + encoded.size > PROJECTION_BYTE_LIMIT:
                return False
            entry.encoded = encoded
            self._trim()
            return True

    def _trim(self) -> None:
        while len(self._entries) > 2 or self.retained_bytes > PROJECTION_BYTE_LIMIT:
            del self._entries[next(iter(self._entries))]

    def detach(self) -> TargetProjections:
        """交还已采用的冻结块，旧执行的迟到编码失去发布资格。"""
        target = TargetProjections()
        with self._lock:
            self._generation += 1
            target._entries, self._entries = self._entries, target._entries
        return target

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._entries.clear()
