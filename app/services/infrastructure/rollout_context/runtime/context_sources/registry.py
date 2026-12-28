"""Context source registration 与 durable control state owner。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from types import EllipsisType

from app.domain.itemized.epoch.root_compilation import RETIRED_INSTRUCTION_SOURCE_IDS
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
        ContextSourceControlBatch,
        ContextSourceControlMutation,
        ContextSourceControlOperation,
        ContextSourceControlState,
        ContextSourceRebuildState,
        ContextSourceTrackingStatus,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
        ContextSourceDescriptor,
        ContextSourceTrackingStateConflict,
        _normalize_skill_name,
        next_skill_selection_sequence,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.state import (
        SourceState,
)


class SourceRegistryMixin:
        _sources: dict[str, SourceState]
        _control_batch: ContextSourceControlBatch | None = None
        _source_ids_by_kind_and_name: dict[tuple[str, str], str]

        def has_source(self, source_id: str) -> bool:
            return source_id in self._sources

        def tracked_source_ids(self, source_kind: str) -> tuple[str, ...]:
            """包含冷恢复后尚未装回 descriptor 的已跟踪来源。"""
            return tuple(source_id for source_id, state in self._sources.items()
                         if state.source_kind == source_kind and state.tracked)

        def refresh_control_states(self, states: tuple[ContextSourceControlState, ...] | None = None) -> None:
            """初始化及新 activation 边界从唯一 owner 对齐已提交控制状态。

            不读取来源正文；相同 revision 的内存正文和未提交 pending 保留。
            名称索引仍由 effective catalog 决定，重水合不改绑原 tracked 来源。
            """
            owner, port = self._owner, self._control_state_port
            if owner is None or port is None:
                return
            refreshed: dict[str, SourceState] = {}
            seen: set[str] = set()
            if states is None:
                states = port.load_context_source_control_states(owner)
            for stored in states:
                if stored.owner != owner:
                    raise RuntimeError(
                        "ContextSourceManager 恢复的控制状态 owner 不匹配: "
                        f"expected=({owner.session_id},{owner.thread_id}) "
                        f"actual=({stored.owner.session_id},{stored.owner.thread_id})"
                    )
                if stored.source_id in seen:
                    raise RuntimeError(
                        "ContextSourceManager 持久化控制状态存在重复 source_id: "
                        f"source_id={stored.source_id}"
                    )
                seen.add(stored.source_id)
                if stored.source_id in RETIRED_INSTRUCTION_SOURCE_IDS:
                    continue
                old = self._sources.get(stored.source_id)
                if old is not None and stored.state_revision <= old.persisted_state_revision:
                    if stored.state_revision != old.persisted_state_revision or stored.durable_fields() != old.persisted_fields:
                        raise RuntimeError("context-source-control-state-conflict: 持久控制版本回退或同版本事实变化")
                    continue
                # 已采用的 B→C 可能只提交了 B。只推进持久水位，不能覆盖 C 或其后的观察。
                if (old is not None and old.adopted_control_revision is not None
                        and stored.state_revision <= old.adopted_control_revision):
                    if (stored.source_kind, stored.name, stored.binding_revision, stored.tracking_status,
                            stored.selection_sequence) != (
                        old.source_kind, old.name, old.binding_revision, old.tracking_status, old.selection_sequence,
                    ):
                        raise RuntimeError("context-source-control-state-conflict: 在途来源绑定已变化")
                    if stored.state_revision == old.adopted_control_revision:
                        if stored.latest_visible_committed_revision != old.latest_visible_committed_revision:
                            raise RuntimeError("context-source-control-state-conflict: 来源提交与采用位置不符")
                        if old.latest_revision == stored.latest_revision:
                            old.adopted_control_revision = None
                    old.persisted_state_revision = stored.state_revision
                    old.persisted_fields = stored.durable_fields()
                    continue
                state = SourceState.from_control_state(stored)
                if old is not None:
                    if old.descriptor is not None:
                        state.bind_descriptor(old.descriptor)
                    # 未发送的应用被关闭后，哪怕观察版本没变，也须由 owner 重新观察并入队。
                    if (old.latest_revision == state.latest_revision
                            and old.latest_visible_committed_revision == state.latest_visible_committed_revision):
                        state.latest_content = old.latest_content
                        state.observed_revisions = list(old.observed_revisions)
                    if old.latest_visible_committed_revision == state.latest_visible_committed_revision:
                        state.latest_visible_committed_content = old.latest_visible_committed_content
                    if stored.source_id in self._pending and old.latest_revision == state.latest_revision and (
                        state.latest_revision != state.latest_visible_committed_revision
                        or state.selection_sequence != state.latest_visible_selection_sequence
                    ):
                        state.pending_kind = old.pending_kind
                refreshed[stored.source_id] = state

            tracked_by_name: dict[str, str] = {}
            for state in (self._sources | refreshed).values():
                if state.source_kind == "skill" and state.tracked:
                    normalized = _normalize_skill_name(state.name)
                    previous = tracked_by_name.get(normalized)
                    if previous is not None:
                        raise ContextSourceTrackingStateConflict(
                            "tracking-state-conflict: 持久化控制状态存在同 normalized "
                            f"name 的多个 active registration: name={normalized} "
                            f"source_ids={sorted((previous, state.source_id))}"
                        )
                    tracked_by_name[normalized] = state.source_id
            for source_id, state in refreshed.items():
                if source_id not in self._sources:
                    self._source_ids_by_kind_and_name[(state.source_kind, _normalize_skill_name(state.name))] = source_id
                self._sources[source_id] = state
                if state.pending_kind is None:
                    self._pending.pop(source_id, None)
                if not state.tracked:
                    self._pending_observations.pop(source_id, None)

        def register(
            self,
            descriptor: ContextSourceDescriptor,
            *additional_descriptors: ContextSourceDescriptor,
            binding_revision: str | None = None,
            tracking_status: ContextSourceTrackingStatus = "untracked",
            rebuild: ContextSourceRebuildState | None | EllipsisType = ...,
        ) -> None:
            """登记来源；恢复后的 registration 在这里重新绑定 Registry descriptor。

            ``tracking_status`` 允许受信来源（如 AGENTS.md）以 tracked 身份登记，
            使其首帧与后续 delta 都能走事件驱动的 pending 路径；已存在的
            registration 重新绑定时保持原 tracking 状态，不因重复注册降级。

            Skill source owner 从冻结 activation snapshot 的 Skill catalog facet
            revision 提供 ``binding_revision``，表示目录/来源绑定版本；它不同于
            observation 产生的来源内容 ``latest_revision``，不得将两者互相冒充。
            """
            if binding_revision is not None and (
                not isinstance(binding_revision, str) or not binding_revision
            ):
                raise ValueError("register.binding_revision 必须是非空字符串或 None")
            if tracking_status not in {"tracked", "untracked"}:
                raise ValueError(
                    "register.tracking_status 只能是 tracked 或 untracked: "
                    f"{tracking_status!r}"
                )
            # 同批目录只在入口对齐 rebuild；各来源仍独立校验 descriptor 并持久化控制状态。
            self.refresh_context_rebuild_state(rebuild)
            for candidate_descriptor in (descriptor, *additional_descriptors):
                state = self._registration_candidate(candidate_descriptor, binding_revision, tracking_status)
                # 描述符重绑不改变已确认的控制事实。新的观察或绑定仍由原 owner 核对 CAS。
                previous = self._sources.get(state.source_id)
                if previous is not None and previous.persisted_state_revision and previous.binding_revision == state.binding_revision:
                    self._install_registration(state)
                    continue
                self._persist_control_state(state, operation="register")
                self._install_registration(state)

        def _registration_candidate(
            self, descriptor: ContextSourceDescriptor, binding_revision: str | None,
            tracking_status: ContextSourceTrackingStatus = "untracked",
        ) -> SourceState:
            """从已对齐的控制状态准备绑定；成功 mutation 后才安装 registration。"""
            state = self._sources.get(descriptor.source_id)
            if state is None:
                state = SourceState(
                    source_id=descriptor.source_id,
                    source_kind=descriptor.source_kind,
                    name=descriptor.name,
                    descriptor=descriptor,
                    description=descriptor.description,
                    binding_revision=binding_revision,
                    tracking_status=tracking_status,
                )
            else:
                if tracking_status == "tracked" and not state.tracked:
                    raise RuntimeError(f"context-source-not-tracked: source_id={state.source_id}")
                state = replace(state)
                state.bind_descriptor(descriptor)
                if binding_revision is not None:
                    state.binding_revision = binding_revision
            return state

        def _install_registration(self, state: SourceState) -> None:
            self._sources[state.source_id] = state
            # 名称只在同一种来源内选择；Skill 不得覆盖同名 instruction。
            # 同类索引保持最近 catalog 注册顺序，但不自动改绑 active registration，
            # untrack 仍按 active tracked registration 定位原 registration。
            key = (state.source_kind, _normalize_skill_name(state.name))
            self._source_ids_by_kind_and_name.pop(key, None)
            self._source_ids_by_kind_and_name[key] = state.source_id

        def _set_tracking_status(
            self, state: SourceState, status: ContextSourceTrackingStatus,
        ) -> SourceState:
            """唯一 owner 确认 tracking 后再替换内存，写入失败允许原状态重试。"""
            if status not in {"tracked", "untracked"}:
                raise ValueError(f"非法 tracking_status: {status!r}")
            candidate = replace(state, tracking_status=status)
            self._persist_control_state(
                candidate, operation="track" if status == "tracked" else "untrack",
            )
            self._sources[state.source_id] = candidate
            return candidate

        def metadata(self) -> tuple[Mapping[str, str], ...]:
            """仅返回模型可见的 name/description，不返回路径。"""
            result: list[Mapping[str, str]] = []
            for state in self._registered_states():
                descriptor = state.descriptor
                if descriptor is None:
                    continue
                result.append(
                    {"name": descriptor.name, "description": descriptor.description}
                )
            return tuple(result)

        def descriptors(self) -> tuple[ContextSourceDescriptor, ...]:
            """返回已注册来源的内部 descriptor，供受信 source owner 对账。"""
            return tuple(
                state.descriptor
                for state in self._registered_states()
                if state.descriptor is not None
            )

        def _registered_states(self) -> tuple[SourceState, ...]:
            """按最近一次 register 的 catalog 顺序返回有 descriptor 的状态。"""
            states: list[SourceState] = []
            for source_id in self._source_ids_by_kind_and_name.values():
                state = self._sources.get(source_id)
                if state is not None and state.descriptor is not None:
                    states.append(state)
            return tuple(states)

        def _persist_control_state(
            self,
            state: SourceState,
            *,
            operation: ContextSourceControlOperation,
            replaced_state: SourceState | None = None,
        ) -> None:
            """唯一 owner 确认候选；rebind 的新观察和旧冻结同事务提交。"""
            port, owner = self._control_state_port, self._owner
            if port is None or owner is None or not state.has_durable_interest():
                if operation == "activate_skill":
                    state.selection_sequence = next_skill_selection_sequence(
                        state.source_id, tuple((value.source_id, value.selection_sequence)
                            for value in self._sources.values()
                            if value.source_kind == "skill" and _normalize_skill_name(value.name) == _normalize_skill_name(state.name)),
                    )
                return
            # 单项决策和建图登记共用控制事务，CAS 与 applied 核对不另开 Rollout 读快照。
            if self._control_batch is None:
                ids = {state.source_id}
                if replaced_state is not None:
                    ids.add(replaced_state.source_id)
                transaction = port.context_source_control_batch(owner, frozenset(ids))
            else:
                transaction = nullcontext(self._control_batch)
            with transaction as batch:
                durable = batch.states.get(state.source_id)
                if (operation == "register" and state.adopted_control_revision is not None and durable is not None
                        and state.binding_revision == durable.binding_revision
                        and state.tracking_status == durable.tracking_status):
                    return
                snapshot = self._control_state_snapshot(state, durable)
                replaced = (
                    self._control_state_snapshot(replaced_state, batch.states.get(replaced_state.source_id))
                    if replaced_state is not None else None
                )
                receipt = batch.apply(ContextSourceControlMutation(operation, snapshot, replaced))
            pairs = [(state, receipt.state)]
            if replaced_state is not None:
                if receipt.replaced_state is None:
                    raise RuntimeError("context source 控制端口缺少 rebind 旧 registration 回执")
                pairs.append((replaced_state, receipt.replaced_state))
            for candidate, stored in pairs:
                if stored.owner != owner or stored.source_id != candidate.source_id:
                    raise RuntimeError("context source 控制端口返回不匹配的 registration")
            for candidate, stored in pairs:
                candidate.persisted_state_revision = stored.state_revision
                candidate.persisted_fields = stored.durable_fields()
                candidate.selection_sequence = stored.selection_sequence
                candidate.latest_visible_selection_sequence = stored.latest_visible_selection_sequence

        def _control_state_snapshot(
            self, state: SourceState, durable: ContextSourceControlState | None,
        ) -> ContextSourceControlState:
            """只准备 CAS 输入；容许晚到 seal receipt，不吸收其它 writer 的变化。"""
            owner = self._owner
            if owner is None:
                raise RuntimeError("持久控制快照缺少 SessionThread owner")
            if durable is not None and durable.state_revision != state.persisted_state_revision:
                # seal 可以在 CSM 确认前推进 applied；观察路径只对齐这一个变化，
                # 不吸收其它 writer 的 observed/tracking 漂移。
                before_seal = replace(
                    durable, latest_visible_committed_revision=state.latest_visible_committed_revision,
                    latest_visible_selection_sequence=state.latest_visible_selection_sequence,
                )
                # 真实 rebuild seal 同时提交 frozen observed/applied；确认前晚到的
                # observation 只吸收这一精确 receipt 的 CAS，不覆盖其它控制变化。
                batch = self._rebuild_source_batch
                frozen = next((
                    source for source in (() if batch is None else batch.sources)
                    if source.descriptor.source_id == state.source_id
                ), None)
                original = self._rebuild_control_states.get(state.source_id)
                if frozen is not None and original is not None and (
                    frozen.expected_control_revision is not None
                    and durable.state_revision == frozen.expected_control_revision + 1
                    and durable.latest_revision == frozen.revision
                    and durable.latest_visible_committed_revision == frozen.revision
                ):
                    before_seal = replace(
                        before_seal, latest_revision=original.latest_revision,
                    )
                if before_seal.durable_fields() != state.persisted_fields:
                    raise RuntimeError(
                        "context-source-control-state-conflict: observed/tracking 已被其它 writer 推进"
                    )
            return ContextSourceControlState(
                owner=owner,
                source_id=state.source_id,
                source_kind=state.source_kind,
                name=state.name,
                binding_revision=state.binding_revision,
                tracking_status=state.tracking_status,
                latest_visible_committed_revision=(
                    durable.latest_visible_committed_revision if durable is not None else None
                ),
                latest_revision=state.latest_revision,
                state_revision=durable.state_revision if durable is not None else state.persisted_state_revision,
                selection_sequence=state.selection_sequence,
                latest_visible_selection_sequence=(durable.latest_visible_selection_sequence if durable is not None else 0),
            )

__all__ = ["SourceRegistryMixin"]
