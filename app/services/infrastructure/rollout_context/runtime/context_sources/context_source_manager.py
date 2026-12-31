"""上下文来源生命周期协调器的 facade。

具体职责按 owner 拆分到 registry、skill_catalog、lifecycle 与 delta mixin；
本模块只负责公开合同、运行时字段装配和 mixin 组合，保持既有导入路径稳定。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from copy import copy
from types import EllipsisType

from app.domain.itemized.epoch.root_compilation import RETIRED_INSTRUCTION_SOURCE_IDS
from app.services.infrastructure.events.channel_events import ContextSourceEvent
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceControlState,
    ContextSourceControlStatePort,
    ContextSourceOwnerKey,
    ContextSourceRebuildState,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    SourceDeltaMixin,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.lifecycle import (
    SourceLifecycleMixin,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    CommittedContextSourceBatch,
    ContextSourceDelta,
    ContextSourceDescriptor,
    ContextSourceTrackingStateConflict,
    PendingContextSourceBatch,
    PendingSourceObservation,
    PublishedContextSourceRevision,
    SkillCatalogActivationSnapshot,
    SkillCatalogBinding,
    SkillCatalogSnapshotConflict,
    SkillLoadAppendStatus,
    SkillLoadMode,
    SkillLoadReceipt,
    SkillLoadStatus,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.registry import (
    SourceRegistryMixin,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.skill_catalog import (
    SkillCatalogMixin,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.state import (
    SourceState,
)


class ContextSourceManager(
    SourceRegistryMixin,
    SkillCatalogMixin,
    SourceLifecycleMixin,
    SourceDeltaMixin,
):
    """管理已注册 source 的激活状态，不拥有 watcher 或持久化 writer。

    ``owner`` 与 ``control_state_port`` 必须同时提供：owner 是精确
    ``(session_id, thread_id)``，端口是唯一 ContextStore owner 暴露的控制状态
    读写能力。两者省略时 CSM 是纯内存对象（不满足重启恢复合同）。
    """

    def __init__(
        self,
        *,
        owner: ContextSourceOwnerKey | None = None,
        control_state_port: ContextSourceControlStatePort | None = None,
        lifecycle_event_sink: Callable[[ContextSourceEvent], None] | None = None,
    ) -> None:
        if (owner is None) != (control_state_port is None):
            raise ValueError(
                "ContextSourceManager 的 owner 与 control_state_port 必须同时提供或同时省略"
            )
        self._owner = owner
        self._control_state_port = control_state_port
        self._lifecycle_event_sink = lifecycle_event_sink
        self._last_model_call_receipt: CommittedContextSourceBatch | None = None
        self._sources: dict[str, SourceState] = {}
        self._source_ids_by_kind_and_name: dict[tuple[str, str], str] = {}
        self._pending: dict[str, None] = {}
        self._skill_activation_snapshot: SkillCatalogActivationSnapshot | None = None
        self._pending_observations: dict[str, PendingSourceObservation] = {}
        self._rebuild_transition_id: str | None = None
        self._rebuild_source_batch: PendingContextSourceBatch | None = None
        self._rebuild_control_states: dict[str, ContextSourceControlState] = {}
        self._published_source_revisions: dict[str, PublishedContextSourceRevision] = {}
        self._published_revision_supplier: Callable[
            [tuple[ContextSourceDescriptor, ...]], tuple[PublishedContextSourceRevision, ...]
        ] | None = None
        self.refresh_control_states()

    @contextmanager
    def registration_batch(self, source_ids: frozenset[str]) -> Iterator[ContextSourceManager]:
        """建图时对同一批已知来源逐项 register/observe，提交前不发布候选或事件。"""
        self.refresh_context_rebuild_state()
        owner, port = self._owner, self._control_state_port
        transaction = (
            port.context_source_control_batch(owner, source_ids)
            if port is not None and owner is not None else nullcontext(None)
        )
        # register 先复制并绑定单个 SourceState，observe 只修改本批新绑定的对象。
        draft = copy(self)
        draft._sources = self._sources.copy()
        draft._source_ids_by_kind_and_name = self._source_ids_by_kind_and_name.copy()
        draft._pending = self._pending.copy()
        draft._published_source_revisions = self._published_source_revisions.copy()
        events: list[ContextSourceEvent] = []
        draft._lifecycle_event_sink = events.append
        with transaction as batch:
            draft._control_batch = batch
            yield draft
        self._sources = draft._sources
        self._source_ids_by_kind_and_name = draft._source_ids_by_kind_and_name
        self._pending = draft._pending
        self._published_source_revisions = draft._published_source_revisions
        if self._lifecycle_event_sink is not None:
            for event in events:
                self._lifecycle_event_sink(event)

    def needs_runtime_source_restore(self) -> bool:
        """控制刷新后，仅为新来源、变化版本或冷启动补读运行态正文。"""
        return any(
            state.source_kind == "runtime_state" and state.tracked and state.latest_revision is not None
            and (state.latest_content is None or (
                state.latest_visible_committed_revision is not None and state.latest_visible_committed_content is None
            ))
            for state in self._sources.values()
        )

    def frozen_baseline(
        self, source_id: str, applied: str | None, latest: str | None, content: str | None,
        read: Callable[[str], str | None],
    ) -> str | None:
        """优先复用采用位置的正文。调用方可在原 owner 的同一读快照中批量准备。"""
        if applied is None:
            return None
        if applied == latest and content is not None:
            return content
        state = self._sources.get(source_id)
        if state is not None and state.latest_visible_committed_revision == applied:
            if state.latest_visible_committed_content is not None:
                return state.latest_visible_committed_content
            if state.descriptor and applied == state.descriptor.inactive_revision:
                return ""
        return read(applied)

    def recover_baselines(
        self, read: Callable[[ContextSourceDescriptor, str | None], tuple[str, object] | None], *,
        inherit: bool, policy_keys: frozenset[str],
    ) -> dict[str, tuple[str, str]]:
        """普通来源只沿已采用的前驱取回缺失基准。分支前驱不改变目标的控制状态。"""
        inherited = {}
        for state in self._sources.values():
            descriptor = state.descriptor
            if (descriptor is None or not callable(descriptor.read_frozen)
                    or descriptor.policy_key is not None and descriptor.policy_key not in policy_keys
                    or state.latest_visible_committed_content is not None
                    or not state.tracked and state.source_id not in self._pending):
                continue
            if state.latest_visible_committed_revision is None:
                if not (inherit and descriptor.inherit_cut and state.tracked):
                    continue
                prior = read(descriptor, None)
                if prior is None:
                    continue
                content = descriptor.read_frozen(prior[1])
                if prior[0] == state.latest_revision:
                    if content != state.latest_content:
                        raise ValueError(f"source-identity-conflict: 切点版本正文冲突 {state.source_id}")
                else:
                    inherited[state.source_id] = (prior[0], content)
                continue
            # 撤回只发送停用说明，不取回已撤权的旧正文。
            if state.latest_revision == descriptor.inactive_revision and descriptor.inactive_revision is not None:
                continue

            def resolve(revision: str, source=descriptor, decode=descriptor.read_frozen) -> str | None:
                prior = read(source, revision)
                return None if prior is None else decode(prior[1])

            self.restore_committed_baseline(state.source_id, resolve)
        return inherited

    def restore_committed_baseline(self, source_id: str, read_content: Callable[[str], str | None]) -> str | None:
        """只补齐已 applied revision 的内存正文；不改 observation、pending 或控制版本。"""
        state = self._sources[source_id]
        revision = state.latest_visible_committed_revision
        if revision is None or state.latest_visible_committed_content is not None:
            return state.latest_visible_committed_content
        content = self.frozen_baseline(source_id, revision, state.latest_revision, state.latest_content, read_content)
        if content is None:
            return
        if not isinstance(content, str):
            raise TypeError("ContextSourceManager.restore_committed_baseline 正文必须是字符串")
        state.latest_visible_committed_content = content
        if state.latest_revision == revision and state.latest_content is None:
            state.latest_content = content
        return content

    def bind_published_revision_supplier(
        self,
        supplier: Callable[
            [tuple[ContextSourceDescriptor, ...]], tuple[PublishedContextSourceRevision, ...]
        ],
    ) -> None:
        """绑定 source owner 的纯内存冻结出口，CSM 不解析文件或 provider。"""
        self._published_revision_supplier = supplier

    def refresh_context_rebuild_state(
        self,
        rebuild: ContextSourceRebuildState | None | EllipsisType = ...,
        *,
        checkpoint_ns: str = "",
    ) -> ContextSourceRebuildState | None:
        """对齐已提交的目标 tracking/CAS；只回放控制状态，不恢复正文或消费 epoch。

        替换状态前会把当前 manager 已有的内存正文沿用到已发布版本缓存；正文
        不从 rebuild snapshot 或 source owner 读取，冷启动时没有旧内存正文可沿用。
        省略 rebuild 才读取端口；显式 None 是同次准备已经读取的空结果。
        """
        owner, port = self._owner, self._control_state_port
        if owner is None or port is None:
            return None
        if rebuild is ...:
            rebuild = port.load_context_source_rebuild_state(owner, checkpoint_ns=checkpoint_ns)
        if rebuild is None or rebuild.transition.transition_id == self._rebuild_transition_id:
            return rebuild
        self._pending.clear()
        self._pending_observations.clear()
        for stored in rebuild.states:
            if stored.owner != owner:
                raise RuntimeError("context-source-rebuild-conflict: 目标控制状态 owner 不一致")
            if stored.source_id in RETIRED_INSTRUCTION_SOURCE_IDS:
                continue
            old = self._sources.get(stored.source_id)
            if old is not None and old.latest_revision is not None and old.latest_content is not None:
                self._published_source_revisions[stored.source_id] = PublishedContextSourceRevision(
                    stored.source_id, old.latest_revision, old.latest_content,
                )
            state = SourceState.from_control_state(stored)
            if old is not None and old.descriptor is not None:
                state.bind_descriptor(old.descriptor)
            self._sources[stored.source_id] = state
        self._last_model_call_receipt = None
        self._rebuild_source_batch = None
        self._rebuild_transition_id = rebuild.transition.transition_id
        return rebuild


__all__ = [
    "CommittedContextSourceBatch",
    "ContextSourceDelta",
    "ContextSourceDescriptor",
    "ContextSourceManager",
    "ContextSourceTrackingStateConflict",
    "PendingContextSourceBatch",
    "PendingSourceObservation",
    "SkillCatalogActivationSnapshot",
    "SkillCatalogBinding",
    "SkillCatalogSnapshotConflict",
    "SkillLoadAppendStatus",
    "SkillLoadMode",
    "SkillLoadReceipt",
    "SkillLoadStatus",
]
