"""当前执行的有序输入和已提交的跨轮前缀。只有活动执行拥有追加权。"""

from __future__ import annotations

import sys
from collections import ChainMap
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import chain, islice
from typing import TYPE_CHECKING
from weakref import ref

from langchain_core.messages import BaseMessage, HumanMessage

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.plans.contributions import ContextContribution
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.prompting.validation import internal_prompt_metadata
from app.services.infrastructure.rollout_context.assembly.seal_preflight import (
    canonical_tool_pairings,
)
from app.services.infrastructure.rollout_context.assembly.selection_ranges import (
    SelectionLayout,
    selection_page,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundaryConflict,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessageWindow,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    current_execution_writes,
    retained_bytes,
)
from app.services.infrastructure.rollout_context.provider.target_projection import (
    EncodingAttempt,
    TargetProjections,
)
from app.services.infrastructure.rollout_context.storage.catalog.tool_result_identity import (
    _same_tool_result_payload,
    _tool_result_identity,
)
from app.services.mapping.itemized.carrier_dedup import select_item_carriers

if TYPE_CHECKING:
    from app.schemas.internal_v2.session_context import SessionContextResourceDTO
    from app.services.infrastructure.rollout_context.checkpoint.seal.preparation import (
        PreparedProviderContext,
    )
    from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
        _MeasuredObjects,
    )
    from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
        SkillCatalogActivationSnapshot,
    )
    from app.services.infrastructure.rollout_context.storage.catalog.view_membership import (
        InputAppend,
    )
    from app.services.infrastructure.rollout_context.storage.guards import JsonlPrefix
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


def activation_payload_key(frozen: ResourceActivationSnapshotRef, binding: ResourceProvenanceRef) -> tuple[object, ...]:
    return (
        frozen.owner_session_id, frozen.owner_thread_id, binding.resource_id,
        binding.resource_kind, binding.facet, binding.owner_scope, binding.revision, binding.availability,
        binding.content_hash, binding.content_length, binding.source_lineage_digest,
    )


class SelectedItems(Sequence[CanonicalItemRecord]):
    """按选中顺序读取已采用成员。后续采用只追加，旧准备仍停在原切点。"""

    __slots__ = ("_rows", "last_input", "stop", "tail")

    def __init__(self, rows: list[CanonicalItemRecord], tail: tuple[CanonicalItemRecord, ...], *, last_input: int | None) -> None:
        self.last_input = last_input
        self._rows = rows
        self.stop = len(rows)
        self.tail = tail

    def __len__(self) -> int:
        return self.stop + len(self.tail)

    def __iter__(self):
        return chain(islice(self._rows, self.stop), self.tail)

    def __getitem__(self, index):
        position = range(len(self))[index]
        if isinstance(position, range):
            return tuple(self[i] for i in position)
        return self._rows[position] if position < self.stop else self.tail[position - self.stop]

    def extends(self, rows: list[CanonicalItemRecord]) -> bool:
        return self._rows is rows and self.stop == len(rows)


@dataclass(slots=True)
class _SelectedHistory:
    """只收纳已采用成员。单一执行持有追加权，先前的读取窗口固定在各自的 stop。"""

    rows: list[CanonicalItemRecord] = field(default_factory=list)
    by_id: dict[str, CanonicalItemRecord] = field(default_factory=dict)
    messages: set[str] = field(default_factory=set)
    model_calls: set[str] = field(default_factory=set)
    last_input: int | None = None
    size: int = 0


@dataclass(frozen=True, slots=True)
class FrozenChannel:
    """已核验的通道。写窗口沿用私有消息，公开图按访问复制。"""

    sequences: tuple[int, ...]
    messages: tuple[BaseMessage, ...]
    message_bytes: int
    marked: tuple[int, ...]
    jsonl_prefix: JsonlPrefix | None = None
    # 只给本次完整、无过滤的冻结通道登记。允许下一轮证明旧根及工具已全部进入图。
    checkpoint_id: str | None = None
    last_sequence: int = 0

    @classmethod
    def freeze(cls, sequences: tuple[int, ...], suffix: tuple[BaseMessage, ...],
               previous: FrozenChannel | None) -> FrozenChannel:
        start = len(previous.messages) if previous else 0
        marked = tuple(
            i for i, message in enumerate(suffix, start)
            if (isinstance(message, HumanMessage) and message.additional_kwargs.get("lc_evicted_to"))
            or message.response_metadata.get("context_source_protocol") is not None
            or internal_prompt_metadata(message.response_metadata) is not None
        )
        size = retained_bytes(suffix) - sys.getsizeof(suffix)
        if previous is not None:
            marked = previous.marked + marked
            size += previous.message_bytes
            suffix = previous.messages + suffix
        return cls(sequences, suffix, size, marked)

    def materialize(self, suffix: Sequence[BaseMessage] = ()) -> MessageWindow:
        return MessageWindow([*self.messages, *suffix], frozen=self.messages, candidates=set(self.marked))


@dataclass(frozen=True, slots=True)
class CommittedPrefix:
    snapshot: ContextAssemblySnapshot
    layout: SelectionLayout
    history: _SelectedHistory
    projections: TargetProjections
    origin: tuple[str, int]
    history_bytes: int
    size: int
    channel: FrozenChannel | None
    skill_bindings: tuple[ResourceProvenanceRef, ...]
    skill_catalog: SkillCatalogActivationSnapshot | None
    contributions: dict[str, ContextContribution]
    tool_sizes: _MeasuredObjects | None = None

    def matches(self, read: RolloutReadSnapshot, assembly_id: str) -> bool:
        prior = self.snapshot
        if (read.checkpoint_ns or self.layout.assembly_id != assembly_id
                or read.connection.execution is None or read.connection.identity != self.layout.index_identity
                or self.layout.page.rollout_id != read.rollout_id or self.layout.jsonl_prefix is None
                or not self.layout.jsonl_prefix.matches(read.jsonl_path.stat())
                or prior.source_overlay_epoch != read.manifest.source_overlay_epoch
                or self.origin[0] != read.manifest.active_branch_id):
            return False
        # 文件替换、视图改写或已退役的采用不能沿用上一次的正文。
        row = read.connection.execute(
            "SELECT a.snapshot_json,b.last_context_rewrite_sequence FROM context_assemblies a "
            "JOIN context_plans p ON p.assembly_id=a.assembly_id AND p.plan_id=a.plan_id "
            "JOIN branches b ON b.branch_id=? WHERE a.assembly_id=? AND a.session_id=? AND a.thread_id=? "
            "AND a.execution_id=? AND a.turn_id=? AND a.model_call_id=? AND a.snapshot_view_id=? "
            "AND a.plan_id=? AND a.replay_retired_at IS NULL AND p.plan_state='sealed' AND p.draft_manifest IS NULL",
            (self.origin[0], assembly_id, read.session_id, read.thread_id, prior.execution_id,
             prior.turn_id, prior.model_call_id, prior.active_view_id, prior.plan_id),
        ).fetchone()
        page = selection_page(read.connection, self.layout.page.view_id)
        # 纯显式选集不固定视图末块，正常追加可以原地更换它。目录变化仍需失效。
        return (row == (self.layout.snapshot_blob, self.origin[1])
                and page is not None and page.revision == self.layout.page.revision
                and (not self.layout.ranges and self.layout.root is None or page == self.layout.page))


@dataclass(slots=True)
class ChannelRead:
    """单次读取的按序恢复证据。收尾时才冻结跨轮消息。"""

    freeze: bool = False
    input_only: bool = False
    root: InputAppend | None = None
    exact: bool = False
    private_prefix: FrozenChannel | None = None
    slots: list[tuple[str, str, int]] = field(default_factory=list)
    channel: FrozenChannel | None = None


class ActiveSelection:
    def __init__(self) -> None:
        self.projections = TargetProjections()
        self.previous: ContextAssemblySnapshot | None = None
        self.channel: FrozenChannel | None = None
        self.confirmed_assembly_id: str | None = None
        self.origin: tuple[str, int] | None = None
        self.notice_sequence: int | None = None
        self.bodies: Mapping[str, object] = {}
        self.item_sequence: int | None = None
        # 包含未选入上下文的载体。请求顺序只能从 selected_items 取得。
        self._history = _SelectedHistory()
        self.known_items_by_id = ChainMap({}, self._history.by_id)
        self._calls: dict[str, list[CanonicalItemRecord]] = {}
        self.canonical_refs: tuple[ContextRef, ...] | HistoryPages[ContextRef] = ()
        self.payloads: dict[tuple[object, ...], object] = {}
        self.wire_request: Mapping[str, object] | None = None
        self.activation: ResourceActivationSnapshotRef | None = None
        self.resource_refs: tuple[SessionContextResourceDTO, ...] = ()
        self.skill_catalog: SkillCatalogActivationSnapshot | None = None
        self.contributions: dict[str, ContextContribution] = {}
        self._results: dict[tuple[str | None, str, str], CanonicalItemRecord] = {}
        self._tail: dict[str, CanonicalItemRecord] = {}
        self.observe_append: Callable[[], None] | None = None

    @staticmethod
    def _result_key(item: CanonicalItemRecord) -> tuple[str | None, str, str] | None:
        if item.semantic_kind != "tool_result" or item.projection_identity is None:
            return None
        model = item.projection_identity.model_call_id
        identity = _tool_result_identity(item)
        return (item.turn_id, model, identity[1]) if model and identity else None

    def _add(self, item: CanonicalItemRecord) -> None:
        self.known_items_by_id[item.item_id] = item
        identity = item.projection_identity
        if item.semantic_kind == "tool_call" and identity is not None and identity.model_call_id is not None:
            self._calls.setdefault(identity.model_call_id, []).append(item)

    def tool_declarations(self, model_call_id: str) -> tuple[CanonicalItemRecord, ...]:
        return tuple(self._calls.get(model_call_id, ()))

    def append(self, items: Sequence[CanonicalItemRecord], *, context_selected: bool = True) -> tuple[CanonicalItemRecord, ...]:
        """生产方只提供组内序号。整组校验成功后才推进活动位置。"""
        if self.item_sequence is None:
            raise RuntimeError("尚未读取当前选集的提交位置")
        added: dict[str, CanonicalItemRecord] = {}
        accepted = []
        results = {}
        for item in items:
            previous = self.known_items_by_id.get(item.item_id) or added.get(item.item_id)
            if previous is None:
                previous = replace(item, item_sequence=self.item_sequence + len(added) + 1)
                added[item.item_id] = previous
                if (key := self._result_key(item)) is not None and context_selected:
                    other = results.get(key) or self._results.get(key)
                    if other is not None and not _same_tool_result_payload(other, item):
                        raise ItemSchemaError("同一 tool_call_id 的 tool_result 正文发生变化")
                    if other is not None and (
                        other.projection_identity.projection_message_id is None
                    ) == (item.projection_identity.projection_message_id is None):
                        raise ItemSchemaError("同一工具调用重复提交了不同身份的结果载体")
                    results[key] = previous
            elif previous != replace(item, item_sequence=previous.item_sequence):
                raise ValueError(f"同一 canonical item 内容冲突: {item.item_id}")
            accepted.append(previous)
        for item in added.values():
            self._add(item)
            if not context_selected:
                continue
            key = self._result_key(item)
            if key is not None:
                other = self._results.get(key)
                if other is not None:
                    # 已封存的组不重新选入。尚未封存时优先使用图消息，保留并行结果的图顺序。
                    if other.item_id not in self._tail or item.projection_identity.projection_message_id is None:
                        continue
                    del self._tail[other.item_id]
                self._results[key] = item
            self._tail[item.item_id] = item
        self.item_sequence += len(added)
        if context_selected and added and self.observe_append is not None:
            self.observe_append()
        return tuple(accepted)

    def publish(self, snapshot: ContextAssemblySnapshot, prepared: PreparedProviderContext) -> None:
        if self.previous is None or self.origin != prepared.selection_origin or prepared.preparation.transition is not None:
            self.known_items_by_id.clear()
            self._calls.clear()
            self._results.clear()
        selected = prepared.selected_items
        if isinstance(selected, SelectedItems) and selected.extends(self._history.rows):
            adopted = selected.tail
        else:
            # 改写、压缩或跨代重建时保留旧列表，不能让已冻结的试算窗口看见新分支。
            self._history = _SelectedHistory()
            self.known_items_by_id = ChainMap(self.known_items_by_id.maps[0], self._history.by_id)
            adopted = selected
        start = len(self._history.rows)
        self._history.rows.extend(adopted)
        self._history.size += retained_bytes(adopted)
        self.canonical_refs = prepared.canonical_refs
        for index, item in enumerate(adopted, start):
            if item.semantic_kind == "user_input":
                self._history.last_input = index
            if (identity := item.projection_identity) is not None:
                if identity.projection_message_id is not None:
                    self._history.messages.add(identity.projection_message_id)
                if identity.model_call_id is not None:
                    self._history.model_calls.add(identity.model_call_id)
            if item.item_id not in self.known_items_by_id:
                self._add(item)
            self._history.by_id[item.item_id] = item
            if (key := self._result_key(item)) is not None:
                self._results[key] = item
        self._tail = {key: item for key, item in self._tail.items() if item.item_sequence > prepared.item_sequence}
        self.item_sequence = max(self.item_sequence or 0, prepared.item_sequence)
        self.previous = snapshot
        self.origin = prepared.selection_origin
        self.notice_sequence = prepared.notice_sequence
        self.wire_request = prepared.request.wire_request
        if prepared.request.projected_prefix is not None:
            self.projections.publish(prepared.request.projected_prefix)
        else:
            self.projections.clear()
        # 资格身份和已核对的正文一起采用，试算或封存失败不能换掉上一份目录。
        self.payloads = prepared.activation_payloads
        self.activation = prepared.activation
        self.resource_refs = prepared.request.projection.resource_refs
        self.skill_catalog = prepared.skill_catalog
        self.bodies = {
            source.contribution_id: prepared.bodies[source.contribution_id] for source in snapshot.selected_contributions
            if source.contribution_id in prepared.bodies
        }
        if prepared.boundary_inputs:
            self.item_sequence = prepared.boundary_inputs[-1].item_sequence

    def detach(
        self, layout: SelectionLayout | None, snapshot_size: int, history_bytes: int, tool_sizes: _MeasuredObjects,
    ) -> CommittedPrefix | None:
        previous = self.previous
        if (previous is None or self.origin is None or layout is None or layout.assembly_id != previous.assembly_id
                or not previous.turn_id or previous.request_hash is not None
                or layout.snapshot_blob is None or layout.view_revision is None or layout.jsonl_prefix is None
                or len(self._history.rows) != len(layout.index.canonical)
                or self.canonical_refs is not layout.index.input_order
                or any(s.is_tool_receipt or s.source_kind == "history_gap" for s in previous.contributions)):
            return None
        # 后台提交可能将请求绑定到工具结果追加后的后继视图。沿用最终持久坐标。
        previous = previous.with_history_view(layout.page.view_id, layout.view_revision)
        history, self._history = self._history, _SelectedHistory()
        self.known_items_by_id = ChainMap({}, self._history.by_id)
        skills = tuple(b for b in self.activation.bindings if b.resource_kind == "skill") if self.activation else ()
        measured = (self.channel.messages, self.channel.message_bytes + sys.getsizeof(self.channel.messages)) if self.channel else None
        size = (snapshot_size + history.size + self.projections.retained_bytes + len(layout.snapshot_blob)
                + sys.getsizeof(history.rows) + sys.getsizeof(history.by_id) + sys.getsizeof(history.messages)
                + sys.getsizeof(history.model_calls)
                + retained_bytes((layout.exceptions, layout.frames, self.channel, skills, self.skill_catalog, self.contributions), measured=measured))
        size += sys.getsizeof(tool_sizes) + sys.getsizeof(tool_sizes.keys) + sys.getsizeof(tool_sizes.widths)
        return CommittedPrefix(previous, layout, history, self.projections.detach(), self.origin, history_bytes,
                               size, self.channel, skills, self.skill_catalog, self.contributions, tool_sizes)

    def inherit(self, prefix: CommittedPrefix, tail: tuple[CanonicalItemRecord, ...]) -> SelectedItems | None:
        """在新执行的准入与持久边界核验后接续。不继承队列、授权、工具组或旧派发身份。"""
        items = self._extend(prefix.history, tail)
        if not isinstance(items, SelectedItems):
            return None
        self._history = prefix.history
        self.known_items_by_id = ChainMap({}, self._history.by_id)
        self.canonical_refs = prefix.layout.index.input_order
        self.projections = prefix.projections
        # 仅在原前驱和当前尾部都已通过核验后提供给来源 producer，仍按本次来源与授权选用。
        self.contributions = prefix.contributions
        return items

    def begin_encoding(
        self, reference: SealedContextDispatchRef, wire: Mapping[str, object],
        adapter: tuple[str, ...], is_active: Callable[[], bool],
    ) -> EncodingAttempt | None:
        """同次采用的选集和完整冻结正文确定切点。协议数组长度不代表帧数。"""
        snapshot = self.previous
        if (snapshot is None or self.wire_request is not wire or reference.checkpoint_ns
                or snapshot.assembly_id != reference.assembly_id or snapshot.execution_id != reference.execution_id
                or snapshot.plan_id != reference.attempt_key or snapshot.provider_version != reference.provider_version):
            return None
        history = wire.get("input" if reference.target_format == "responses" else "messages")
        if not isinstance(history, list):
            return None
        adopted = ref(snapshot)

        def is_current() -> bool:
            queue = current_execution_writes()
            return (is_active() and queue is not None and (previous := adopted()) is not None
                    and queue.selection.previous is previous)

        return self.projections.begin_encoding(adapter, len(history), is_current=is_current)

    def provisional_positions(self) -> dict[str, int]:
        """只冻结本次尚未采用的尾部，已采用的前缀由原封存索引证明。"""
        return {key: item.item_sequence for key, item in self._tail.items()}

    def selected_tail(self) -> tuple[CanonicalItemRecord, ...]:
        """压缩观察可以在工具组闭合前读取当前已接纳的部分。"""
        return select_item_carriers(tuple(self._tail.values()))

    def prefix_model_calls(self, selected: Sequence[CanonicalItemRecord]) -> set[str] | None:
        if isinstance(selected, SelectedItems) and selected.extends(self._history.rows):
            return self._history.model_calls
        return None

    def selected_items(self, thread_id: str) -> Sequence[CanonicalItemRecord]:
        """封存前驱已经闭合，只校验当前模型产生的工具组。"""
        tail = self.selected_tail()
        tools = {
            ("canonical_item", item.item_id, thread_id): item
            for item in tail if item.semantic_kind in {"tool_call", "tool_result"}
        }
        if tools:
            pairs = canonical_tool_pairings(tools)
            if {identity for pair in pairs for identity in pair} != tools.keys():
                raise ToolProtocolBoundaryConflict("本轮工具声明与结果未闭合", safe_anchors=())
        if self.previous is None:
            return tail
        return self._extend(self._history, tail)

    @staticmethod
    def _extend(history: _SelectedHistory, tail: tuple[CanonicalItemRecord, ...]) -> Sequence[CanonicalItemRecord]:
        # 旧消息的新版本必须交给全量选择器核对替换关系。未选 shadow 不在这个索引中。
        last_input = history.last_input
        for index, item in enumerate(tail, len(history.rows)):
            if item.semantic_kind == "user_input":
                last_input = index
            identity = item.projection_identity
            if (identity is not None and identity.projection_message_id in history.messages
                    or any(relation.relation == "replaces" and (
                        relation.target_kind == "canonical_item"
                        or relation.target_kind == "projection_message" and relation.target_id in history.messages
                    ) for relation in item.provenance_relations)):
                return (*history.rows, *tail)
        return SelectedItems(history.rows, tail, last_input=last_input)
