"""压缩运行入口：只编排原候选 owner 和原后台任务，不另存运行状态。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from threading import RLock
from typing import TYPE_CHECKING, Literal, cast
from weakref import ReferenceType, ref

from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from pydantic import JsonValue

from app.abstractions.background_task_registry import BackgroundTaskRegistryProtocol
from app.core.failures import report_failure
from app.core.identifier import create_uuid_hex
from app.core.shielded_cleanup import run_sync_shielded
from app.core.turn_execution_scope import get_current_turn_execution_scope
from app.domain.background_work import (
    ACTIVE_BACKGROUND_TASK_STATUSES,
    BackgroundTaskDescriptor,
    BackgroundTaskHandle,
)
from app.domain.context_compaction import CompactionSourceChanged
from app.domain.itemized.compaction import (
    IDLE_COMPACTION_CANDIDATE_PREFIX,
    FrozenCompactionRange,
    FrozenCompactionTaskInput,
    FrozenSummaryResult,
    ReadyCompactionCandidate,
    compaction_selection_ids,
    idle_compaction_candidate_id,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.session import ThreadCompactionStatusDTO
from app.services.business.session_service import SessionService
from app.services.infrastructure.compaction_policy.models import (
    AdoptionObservation,
    CacheUsage,
    EndpointIdentity,
    OutputObservation,
    ResolvedPolicySnapshot,
    TailTokenEvidence,
    TimingObservation,
)
from app.services.infrastructure.compaction_policy.service import CompactionPolicyOwner
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    current_execution_writes,
    detached_execution_context,
)
from app.services.infrastructure.rollout_context.runtime.summary_compiler import (
    compaction_history_items,
)

if TYPE_CHECKING:
    from app.agents.providers.wire_finalize import ChatWireProfile, ResponsesWireProfile
    from app.domain.context_compaction import CompactionPolicy, ContextBudget
    from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
    from app.domain.itemized.epoch.prefix_epoch import ParentAssemblyRef
    from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
    from app.domain.itemized.plans.contributions import ContextContribution
    from app.domain.itemized.records import CanonicalItemRecord
    from app.services.business.thread_idle_compaction import ThreadIdleCompaction
    from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
        ProviderContextRequest,
    )
    from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
        ExecutionWrites,
    )
    from app.services.infrastructure.workspace_state_store.thread_idle import (
        ThreadIdlePeriod,
    )


class _CompactionInFlight(Exception):
    def __init__(self, handle: BackgroundTaskHandle) -> None:
        self.handle = handle


@dataclass(frozen=True, slots=True)
class _PendingAdoption:
    candidate_id: str
    summary_item_id: str
    policy_snapshot: ResolvedPolicySnapshot
    foreground_endpoint: EndpointIdentity
    summarizer_endpoint: EndpointIdentity
    before_usage: CacheUsage
    excluded_item_ids: frozenset[str]
    before_tail_evidence: tuple[tuple[str, int], ...] | None
    summary_input_tokens: int | None
    summary_output_tokens: int | None


_MAX_TAIL_EVIDENCE_ITEMS = 4096
_MAX_SUMMARY_USAGE_SETTLEMENTS = 32


def _merge_tail_evidence(
    current: dict[str, int] | None,
    dispatched: dict[str, int] | None,
) -> dict[str, int] | None:
    """合并有据投影；未知、冲突或超出内存上限时整体保持 unknown。"""
    if current is None or dispatched is None:
        return None
    for projection_hash, tokens in dispatched.items():
        previous = current.setdefault(projection_hash, tokens)
        if previous != tokens or len(current) > _MAX_TAIL_EVIDENCE_ITEMS:
            return None
    return current


def _repeated_tail_evidence(
    before: tuple[tuple[str, int], ...] | None,
    after: dict[str, int] | None,
) -> tuple[TailTokenEvidence, ...] | None:
    """只结算采用前后完全相同的封存投影，不把 unknown 当零。"""
    if before is None or after is None:
        return None
    for projection_hash, tokens in before:
        if projection_hash in after and after[projection_hash] != tokens:
            return None
    return tuple(
        TailTokenEvidence(projection_hash=projection_hash, tokens=tokens)
        for projection_hash, tokens in before
        if projection_hash in after
    )


def _cache_usage(usage: Mapping[str, object]) -> CacheUsage:
    """只保留 Provider 已明确上报的计数；缺项继续为 unknown。"""

    def count(source: Mapping[str, object], key: str) -> int | None:
        if key not in source:
            return None
        value = source[key]
        if type(value) is not int or value < 0:
            raise TypeError(f"模型 usage_metadata.{key} 必须是非负整数")
        return value

    details = usage.get("input_token_details")
    if details is not None and not isinstance(details, Mapping):
        raise TypeError("模型 usage_metadata.input_token_details 必须是对象")
    input_details = {} if details is None else details
    return CacheUsage(
        input_tokens=count(usage, "input_tokens"),
        cache_read_input_tokens=count(input_details, "cache_read"),
        cache_creation_input_tokens=count(input_details, "cache_creation"),
    )


def compaction_deadline(deadline: datetime | None) -> datetime:
    now = datetime.now(UTC)
    absolute = deadline if deadline is not None else now + timedelta(seconds=300)
    if absolute.tzinfo is None:
        raise ValueError("压缩操作期限必须带时区")
    scope = get_current_turn_execution_scope()
    scope = None if scope is None else scope.effective_scope
    while scope is not None:
        if scope.deadline is not None:
            absolute = min(absolute, now + timedelta(seconds=scope.deadline - time.monotonic()))
        scope = scope.parent
    return absolute


@dataclass(frozen=True, slots=True)
class _ActiveObservation:
    writes: ReferenceType[ExecutionWrites]
    assembly_id: str
    position: int
    budget: ContextBudget


@dataclass(slots=True)
class _StableObservationState:
    """同一 Thread 代际的稳定提交合并评估。"""

    lifetime_scope: LifetimeScope | None = None
    event_loop: asyncio.AbstractEventLoop | None = None
    task: asyncio.Future[object] | None = None
    dirty: bool = False
    budget: ContextBudget | None = None
    observed_sequence: int = 0
    view_id: str | None = None
    active: _ActiveObservation | None = None
    agent_id: str | None = None
    model_plan: Mapping[str, object] | None = None
    wire_profile: ChatWireProfile | ResponsesWireProfile | None = None
    items: tuple[CanonicalItemRecord, ...] = ()
    reassess: Callable[[Sequence[CanonicalItemRecord]], tuple[ProviderContextRequest, tuple[ContextContribution, ...], ToolSetSnapshot]] | None = None
    source_dirty: bool = False
    sources: tuple[ContextContribution, ...] = ()
    tool_set: ToolSetSnapshot | None = None


@dataclass(slots=True)
class _SummaryTaskState:
    """已受理摘要任务冻结的身份，不随下一次请求准备改变。"""

    task_id: str | None = None
    policy_snapshot: ResolvedPolicySnapshot | None = None
    foreground_endpoint: EndpointIdentity | None = None
    summarizer_endpoint: EndpointIdentity | None = None
    actual_summarizer_endpoint: EndpointIdentity | None = None
    automatic: bool = True
    excluded_item_ids: frozenset[str] | None = None


@dataclass(slots=True)
class _LearningCycleState:
    """当前摘要任务的有限数值证据；不拥有任务执行或候选发布。"""

    endpoint_unattributed: bool = False
    preparation_started_at: float | None = None
    generation_started_at: float | None = None
    generation_input_tokens: int | None = None
    generation_dispatches: int = 0
    generation_active_seconds: float = 0
    foreground_started_at: float | None = None
    foreground_dispatch_endpoint: EndpointIdentity | None = None
    foreground_dispatch_adoption_proven: bool = False
    foreground_dispatch_input_fraction: float | None = None
    foreground_dispatch_repeated_tail: tuple[TailTokenEvidence, ...] | None = None
    last_foreground_usage: CacheUsage | None = None
    pending_adoption: _PendingAdoption | None = None
    adoption_candidate_id: str | None = None
    tail_evidence_started: bool = False
    tail_evidence: dict[str, int] | None = None
    tail_prefix: tuple[ParentAssemblyRef, int] | None = None
    summary_usage_settlements: set[str] = field(default_factory=set)
    summary_usage_observed: bool = False
    summary_input_tokens: int | None = 0
    summary_output_tokens: int | None = 0
    blocked_at: float | None = None
    blocked_input_tokens: int | None = None


@dataclass(slots=True)
class _PreparationScope:
    """组合同一 Thread 代际的三个独立运行职责。"""

    generation: str
    policy: CompactionPolicy
    stable: _StableObservationState = field(default_factory=_StableObservationState)
    task: _SummaryTaskState = field(default_factory=_SummaryTaskState)
    learning: _LearningCycleState = field(default_factory=_LearningCycleState)
    # 下列三个字段只表示下一次准备得到的策略；真实 task 在 note_background 时另行冻结。
    policy_snapshot: ResolvedPolicySnapshot | None = None
    foreground_endpoint: EndpointIdentity | None = None
    summarizer_endpoint: EndpointIdentity | None = None


class AgentSummarizationCompactor:
    """HTTP、模型工具和实际模型准备共用的压缩运行端口。"""

    def __init__(self, *, config_service: ConfigService, saver: RolloutCheckpointSaver,
                 registry: BackgroundTaskRegistryProtocol, sessions: SessionService,
                 policy_owner: CompactionPolicyOwner | None = None,
                 idle: ThreadIdleCompaction | None = None) -> None:
        self._config, self._saver, self._registry, self._sessions = config_service, saver, registry, sessions
        self._preparation_scopes: dict[MutationIntentOwner, _PreparationScope] = {}
        self._foreground_waits: dict[
            MutationIntentOwner, tuple[str, Literal["preparing_idle", "compressing", "recompressing"]],
        ] = {}
        self._scope_lock = RLock()
        self.policy_owner = policy_owner
        self.idle = idle
        from app.runtime.compaction_observation import CompactionObservationWriter

        self._observation_writer = None if policy_owner is None else CompactionObservationWriter(policy_owner)

    async def close(self) -> None:
        if self._observation_writer is not None:
            await self._observation_writer.close()
        if self.policy_owner is not None:
            await run_sync_shielded(self.policy_owner.close)

    async def prune_policy(self) -> None:
        if self.policy_owner is not None:
            await run_sync_shielded(self.policy_owner.prune)

    def record_observation(self, observation: TimingObservation | OutputObservation | AdoptionObservation) -> None:
        try:
            if self._observation_writer is not None and self.policy()[1]:
                self._observation_writer.submit(observation)
        except Exception as error:  # noqa: BLE001 — 观测故障不得改写已完成的模型或采用结果。
            report_failure(error, detail="压缩观测提交失败，保留上一有效策略")

    def resolve_policy(self, model: object, model_plan: Mapping[str, object] | None) -> tuple[
        CompactionPolicy, bool, ResolvedPolicySnapshot | None, EndpointIdentity | None, EndpointIdentity | None,
    ]:
        """只消费已解析模型与内存策略，不构造 SDK 或读取策略数据库。"""
        from app.runtime.provider_model import compaction_endpoint

        policy, enabled = self.policy()
        endpoint = getattr(model, "compaction_endpoint", None)
        if self.policy_owner is None or endpoint is None or model_plan is None:
            return policy, enabled, None, None, None
        foreground = EndpointIdentity.model_validate(endpoint)
        summarizer = compaction_endpoint(model_plan["models"][0], invocation_purpose="compaction")
        if summarizer is None:
            return policy, enabled, None, foreground, None
        explicit = self._config.get_compaction_apply_override()
        resolved = self.policy_owner.resolve(foreground=foreground, summarizer=summarizer,
            explicit_apply=explicit, output_hard_limit_tokens=None)
        return resolved.policy, enabled, resolved, foreground, summarizer

    def policy(self) -> tuple[CompactionPolicy, bool]:
        """下一次准备读取当前配置；策略和自动开关来自同一次快照。"""
        snapshot = self._config.get_snapshot()
        with self._config.use_snapshot(snapshot):
            return self._config.get_compaction_policy(), self._config.is_automatic_compaction_enabled()

    def effective_policy(self, owner: MutationIntentOwner, generation: str, policy: CompactionPolicy, *,
                         snapshot: ResolvedPolicySnapshot | None = None,
                         foreground: EndpointIdentity | None = None, summarizer: EndpointIdentity | None = None) -> CompactionPolicy:
        """登记下一次准备的策略；已受理 task 使用自身另行冻结的快照。"""
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if scope is None:
                scope = _PreparationScope(generation, policy)
                self._preparation_scopes[owner] = scope
            elif scope.generation != generation:
                # 请求代际变化只替换下一次准备输入；已受理后台 task 的身份、
                # 起点和阻断区间继续归原 task，不被新 seal 覆盖。
                scope.generation, scope.policy = generation, policy
                scope.stable = _StableObservationState(
                    lifetime_scope=scope.stable.lifetime_scope,
                    event_loop=scope.stable.event_loop,
                )
            if snapshot is not None:
                scope.policy_snapshot, scope.foreground_endpoint, scope.summarizer_endpoint = snapshot, foreground, summarizer
            return policy

    def _resolve_output_policies(
        self,
        owner: MutationIntentOwner,
        model_plan: Mapping[str, object],
    ) -> dict[str, ResolvedPolicySnapshot]:
        """仅从冻结模型计划解析新 task 的端点与显式输出硬上限。"""
        if self.policy_owner is None:
            return {}
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            foreground = None if scope is None else scope.foreground_endpoint

        from app.runtime.provider_model import (
            compaction_endpoint,
            provider_model_capacity,
        )

        models = model_plan.get("models")
        if not isinstance(models, Sequence) or isinstance(models, (str, bytes)):
            raise TypeError("压缩模型计划 models 必须是数组")
        explicit_apply = self._config.get_compaction_apply_override()
        resolved: dict[str, ResolvedPolicySnapshot] = {}
        for model_config in models:
            if not isinstance(model_config, Mapping):
                raise TypeError("压缩模型计划候选必须是对象")
            endpoint = compaction_endpoint(
                model_config,
                invocation_purpose="compaction",
            )
            if endpoint is None:
                continue
            hard_limit = provider_model_capacity(
                dict(model_config),
            ).output_reservation_tokens
            snapshot = self.policy_owner.resolve(
                # 输出分组只依赖摘要端点和 stage。手动／冷入口没有真实前台
                # 身份时仅借摘要身份完成输出快照，时机观测仍因缺真实身份跳过。
                foreground=endpoint if foreground is None else foreground,
                summarizer=endpoint,
                explicit_apply=explicit_apply,
                output_hard_limit_tokens=hard_limit,
            )
            resolved[endpoint.stable_key] = snapshot
        return resolved

    def bind_observation(self, owner: MutationIntentOwner, lifetime_scope: LifetimeScope) -> None:
        """只绑定真实 Thread 代的 scope；稳定提交不创建另一套常驻任务。"""
        policy, _enabled = self.policy()
        if self._observation_writer is not None:
            self._observation_writer.bind()
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if scope is None:
                scope = _PreparationScope("", policy)
                self._preparation_scopes[owner] = scope
            scope.stable.lifetime_scope = lifetime_scope
            scope.stable.event_loop = asyncio.get_running_loop()
            scope.stable.budget = None
        lifetime_scope.register(lambda: self._release_observation(owner, lifetime_scope), label="compaction-observation")

    def _release_observation(self, owner: MutationIntentOwner, lifetime_scope: LifetimeScope) -> None:
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if (
                scope is not None
                and scope.stable.lifetime_scope is lifetime_scope
            ):
                self._preparation_scopes.pop(owner)

    def seed_observation(
        self, owner: MutationIntentOwner, budget: ContextBudget, item_sequence: int, generation: str,
        *, agent_id: str, model_plan: Mapping[str, object], view_id: str | None = None,
        wire_profile: ChatWireProfile | ResponsesWireProfile,
        reassess_sources: Callable[[Sequence[CanonicalItemRecord]], tuple[ProviderContextRequest, tuple[ContextContribution, ...], ToolSetSnapshot]] | None = None,
    ) -> None:
        """只消费实际已封存请求的完整预算及同一冻结快照序号。"""
        writes = current_execution_writes()
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if scope is None or scope.generation != generation:
                return
            stable = scope.stable
            stable.budget, stable.observed_sequence = budget, item_sequence
            stable.view_id = view_id
            stable.agent_id, stable.model_plan = agent_id, model_plan
            stable.wire_profile = wire_profile
            stable.items, stable.source_dirty = (), False
            stable.reassess = reassess_sources
            stable.sources, stable.tool_set = (), None
            stable.active = None
            if writes is not None and writes.owner == (owner.session_id, owner.thread_id):
                selection = writes.selection
                if selection.previous is not None:
                    stable.active = _ActiveObservation(ref(writes), selection.previous.assembly_id, writes.position, budget)
                    selection.observe_append = partial(self.observe_committed, owner)

    def invalidate_observation(self, owner: MutationIntentOwner) -> None:
        """来源提交只合并标记；沿原冻结 compiler 重评完整 wire，避免新旧正文累加。"""
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if scope is not None:
                scope.stable.source_dirty = True
        self.observe_committed(owner)

    def observe_committed(self, owner: MutationIntentOwner) -> None:
        """接纳和提交仅合并置脏，在原事件循环读取一致的选集尾部。"""
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            stable = None if scope is None else scope.stable
            if (stable is None or stable.budget is None or stable.event_loop is None
                    or stable.lifetime_scope is None or stable.lifetime_scope.state != "open"
                    or stable.dirty):
                return
            stable.dirty = True
            stable.event_loop.call_soon_threadsafe(
                self._start_observation, owner, scope, context=detached_execution_context(),
            )

    def _start_observation(self, owner: MutationIntentOwner, scope: _PreparationScope) -> None:
        with self._scope_lock:
            stable = scope.stable
            if (self._preparation_scopes.get(owner) is not scope or stable.lifetime_scope is None
                    or stable.lifetime_scope.state != "open"):
                return
            if stable.task is None or stable.task.done():
                generation = scope.generation
                stable.task = stable.lifetime_scope.start_task(
                    lambda: self._observe_stable_items(owner, scope, generation), label="compaction-stable-items")

    async def _observe_stable_items(
        self,
        owner: MutationIntentOwner,
        scope: _PreparationScope,
        generation: str,
    ) -> None:
        from langchain_core.messages import message_to_dict

        from app.agents.providers.chat_history_projection import finalize_chat_messages
        from app.agents.providers.request_budget import estimate_wire_input
        from app.agents.providers.wire_finalize import (
            ChatWireProfile,
        )
        from app.domain.context_compaction import ContextBudget, InputTokenEstimate
        from app.services.infrastructure.rollout_context.provider.native_request import (
            project_message_inputs,
        )
        from app.services.mapping.itemized.canonical_langchain import (
            project_canonical_items,
        )

        while True:
            with self._scope_lock:
                stable = scope.stable
                if (
                    self._preparation_scopes.get(owner) is not scope
                    or scope.generation != generation
                    or not stable.dirty
                ):
                    return
                stable.dirty = False
                budget, sequence, profile = stable.budget, stable.observed_sequence, stable.wire_profile
                source_dirty, reassess = stable.source_dirty, stable.reassess
                stable.source_dirty = False
                retained_items, active = stable.items, stable.active
                initial_sources, initial_tool_set = stable.sources, stable.tool_set
            if budget is None or profile is None:
                return
            writes = active.writes() if active is not None else None
            base = budget
            if writes is not None:
                selection = writes.selection
                previous = selection.previous
                if previous is None or previous.assembly_id != active.assembly_id:
                    continue
                last_sequence = selection.item_sequence
                if last_sequence == sequence and not source_dirty:
                    continue
                # 图消息可替换同一调用的实时载体。只重算本次 seal 之后的尾部，不能累加两份。
                items = all_items = tuple(item for item in selection.selected_tail() if item.status == "completed")
                base = active.budget
                source_dirty |= initial_tool_set is not None
            if not self.policy()[1]:
                return
            # 热路径只读内存，触及磁盘或重新编译来源时才需要 Session 准入。
            admission = self._sessions.session_read_admission(owner.session_id) if writes is None or source_dirty else nullcontext()
            async with admission:
                if writes is None:
                    pages = []
                    last_sequence = sequence
                    while True:
                        last_sequence, page, more = await run_sync_shielded(
                            self._saver._storage.compactions.observation_increment,
                            owner.session_id, owner.thread_id, after_sequence=last_sequence,
                        )
                        pages.extend(page)
                        if not more:
                            break
                    items = tuple(pages)
                    all_items = (*retained_items, *items)
                if source_dirty:
                    if reassess is None:
                        raise RuntimeError("稳定来源观察缺少原冻结请求的只读编译端口")
                    request, initial_sources, initial_tool_set = await run_sync_shielded(reassess, all_items)
                    updated = request.budget(budget.capacity)
                else:
                    messages = project_canonical_items(items, include_runtime_notices=False, include_summaries=False, preserve_order=True)
                    # 增量预算仍可筹备替代旧媒体的摘要；派发会核对实际投影的必需输入。
                    omitted_required: set[str] = set()
                    if isinstance(profile, ChatWireProfile):
                        wire = {"messages": finalize_chat_messages(messages, profile=profile, omitted_required=omitted_required)}
                    else:
                        wire = {"input": [entry for message in messages for entry in project_message_inputs(
                            message_to_dict(message), target_source=profile.model_source,
                            target_capabilities=profile.replay_capabilities(),
                            omitted_required=omitted_required,
                        )[0]]}
                    increment = estimate_wire_input(wire) if messages else None
                    empty = estimate_wire_input({"messages" if isinstance(profile, ChatWireProfile) else "input": []})
                    updated = base if increment is None else ContextBudget(capacity=budget.capacity,
                        estimate=InputTokenEstimate(known_tokens=base.estimate.known_tokens + increment.known_tokens - empty.known_tokens,
                            unknown_parts=tuple(sorted({*base.estimate.unknown_parts, *increment.unknown_parts})),
                            source="utf8-stable-items:v1"))
                with self._scope_lock:
                    if (
                        self._preparation_scopes.get(owner) is not scope
                        or scope.generation != generation
                        or stable.lifetime_scope.state != "open"
                    ):
                        return
                    if writes is not None and (writes.selection is not selection or selection.previous is not previous):
                        continue
                    if stable.budget is not budget or stable.observed_sequence != sequence:
                        continue
                    stable.budget, stable.observed_sequence = updated, last_sequence
                    stable.items = all_items
                    stable.sources, stable.tool_set = initial_sources, initial_tool_set
                budget = updated
            policy = scope.policy
            if budget.decision(policy, auto_summarize=True) not in {"prepare", "compact"}:
                continue
            if writes is not None:
                # 摘要仅引用已封存前缀，无需等待触发观察的工具结果落盘。
                await writes.flush(active.position)
                if writes.selection is not selection or selection.previous is not previous:
                    continue
            if not self.policy()[1]:
                return
            with self._scope_lock:
                if self._preparation_scopes.get(owner) is not scope or scope.generation != generation:
                    return
                if scope.stable.budget is not budget or stable.source_dirty:
                    continue
                agent_id, recipe, view_id = stable.agent_id, stable.model_plan, stable.view_id
            if agent_id is None or recipe is None:
                raise RuntimeError("稳定上下文观察缺少实际请求冻结的 Agent／模型引用")
            handle = await self.request(owner, agent_id=agent_id, model_plan=recipe, expected_view_id=view_id,
                initial_sources=initial_sources, initial_tool_set=initial_tool_set,
                target_constraint={"capacity": budget.capacity.model_dump(mode="json"),
                    "policy": policy.model_dump(mode="json", exclude={"prepare_fraction"})})
            if handle is not None:
                self.note_background(owner, handle.task_id)

    def note_background(
        self,
        owner: MutationIntentOwner,
        task_id: str,
        *,
        output_policies: Mapping[str, ResolvedPolicySnapshot] | None = None,
        automatic: bool = True,
        frozen: FrozenCompactionRange | None = None,
    ) -> None:
        """新 task 冻结本轮身份；复用同 task 不接受后续准备覆盖。"""
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            task = None if scope is None else scope.task
            learning = None if scope is None else scope.learning
            if (
                scope is not None
                and task is not None
                and learning is not None
                and task.task_id == task_id
                and frozen is not None
                and task.excluded_item_ids is None
                and not learning.tail_evidence_started
            ):
                task.excluded_item_ids = frozenset(
                    ref.ref_id for ref in frozen.refs
                )
            if scope is not None and task is not None and task.task_id != task_id:
                policies = {} if output_policies is None else dict(output_policies)
                planned = scope.summarizer_endpoint
                scope.task = _SummaryTaskState(
                    task_id=task_id,
                    policy_snapshot=(
                        None
                        if planned is None
                        else policies.get(planned.stable_key)
                    )
                    or scope.policy_snapshot,
                    foreground_endpoint=scope.foreground_endpoint,
                    summarizer_endpoint=planned,
                    automatic=automatic,
                    excluded_item_ids=(
                        None
                        if frozen is None
                        else frozenset(ref.ref_id for ref in frozen.refs)
                    ),
                )
                scope.learning = _LearningCycleState(
                    preparation_started_at=time.monotonic(),
                )

    def observe_summary_dispatch(
        self,
        handle: BackgroundTaskHandle,
        endpoint: EndpointIdentity,
    ) -> None:
        """实际 fallback 身份混用时只保留诊断，不让时机样本跨端点学习。"""
        owner = MutationIntentOwner(handle.session_id, handle.thread_id)
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if scope is None or scope.task.task_id != handle.task_id:
                return
            task = scope.task
            learning = scope.learning
            expected = task.summarizer_endpoint
            if expected is None or expected.stable_key != endpoint.stable_key:
                learning.endpoint_unattributed = True
            actual = task.actual_summarizer_endpoint
            if actual is None:
                task.actual_summarizer_endpoint = endpoint
            elif actual.stable_key != endpoint.stable_key:
                learning.endpoint_unattributed = True
            if learning.generation_started_at is None:
                now = time.monotonic()
                learning.generation_started_at = now
                learning.generation_input_tokens = (
                    None if scope.stable.budget is None
                    else scope.stable.budget.estimate.input_tokens
                )
                if learning.foreground_dispatch_endpoint is not None:
                    learning.foreground_started_at = now
                    learning.generation_dispatches += 1
            if not learning.tail_evidence_started:
                learning.tail_evidence_started = True
                learning.tail_evidence = (
                    {} if task.excluded_item_ids is not None else None
                )
            active_foreground = learning.foreground_dispatch_endpoint
            if (
                active_foreground is not None
                and (
                    task.foreground_endpoint is None
                    or active_foreground.stable_key
                    != task.foreground_endpoint.stable_key
                )
            ):
                learning.endpoint_unattributed = True

    def observe_summary_output(
        self,
        handle: BackgroundTaskHandle,
        observation: OutputObservation,
    ) -> None:
        """输出学习不携 task 身份；采用诊断只在匹配 scope 内聚合实报 usage。"""
        self.record_observation(observation)
        owner = MutationIntentOwner(handle.session_id, handle.thread_id)
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if scope is None or scope.task.task_id != handle.task_id:
                return
            learning = scope.learning
            if observation.settlement_id in learning.summary_usage_settlements:
                return
            if len(learning.summary_usage_settlements) >= _MAX_SUMMARY_USAGE_SETTLEMENTS:
                raise RuntimeError(
                    "compaction-summary-usage-capacity: 单任务摘要调用超过 32 次"
                )
            learning.summary_usage_settlements.add(observation.settlement_id)
            learning.summary_usage_observed = True
            learning.summary_input_tokens = (
                None
                if learning.summary_input_tokens is None
                or observation.input_tokens is None
                else learning.summary_input_tokens + observation.input_tokens
            )
            learning.summary_output_tokens = (
                None
                if learning.summary_output_tokens is None
                or observation.total_output_tokens is None
                else learning.summary_output_tokens + observation.total_output_tokens
            )

    def observe_foreground(
        self,
        owner: MutationIntentOwner,
        active: bool,
        *,
        endpoint: EndpointIdentity | None = None,
        snapshot: ContextAssemblySnapshot | None = None,
        usage: Mapping[str, object] | None = None,
    ) -> None:
        """累计真实模型派发，并在采用后的首个成功响应结算有据指标。"""
        now = time.monotonic()
        adoption = None
        try:
            evidence_learning = None
            observed_adoption = None
            adoption_proven = False
            dispatched_tail_evidence = None
            if active and endpoint is not None and snapshot is not None:
                with self._scope_lock:
                    evidence_scope = self._preparation_scopes.get(owner)
                    if evidence_scope is None:
                        return
                    evidence_learning = evidence_scope.learning
                    observed_adoption = evidence_learning.pending_adoption
                    excluded_item_ids = evidence_scope.task.excluded_item_ids
                    previous_prefix = evidence_learning.tail_prefix
                    evidence_requested = evidence_learning.tail_evidence is not None
                if observed_adoption is not None:
                    adoption_proven = any(
                        entry.included and entry.ref.ref_type == "canonical_item"
                        and entry.ref.ref_id == observed_adoption.summary_item_id
                        for entry in snapshot.selection
                    )
                    evidence_requested = adoption_proven and observed_adoption.before_tail_evidence is not None
                    excluded_item_ids = observed_adoption.excluded_item_ids
                    previous_prefix = None
                if evidence_requested and excluded_item_ids is not None:
                    from app.agents.providers.request_budget import (
                        sealed_canonical_token_evidence,
                    )

                    dispatched_tail_evidence = sealed_canonical_token_evidence(
                        snapshot,
                        excluded_item_ids=excluded_item_ids, previous_prefix=previous_prefix,
                    )
            with self._scope_lock:
                scope = self._preparation_scopes.get(owner)
                if scope is None:
                    return
                learning = scope.learning
                if active:
                    if endpoint is None or snapshot is None or learning is not evidence_learning:
                        return
                    learning.foreground_dispatch_endpoint = endpoint
                    pending = learning.pending_adoption
                    learning.foreground_dispatch_adoption_proven = (
                        adoption_proven and pending is observed_adoption
                    )
                    learning.foreground_dispatch_repeated_tail = None
                    learning.foreground_dispatch_input_fraction = (
                        None if scope.stable.budget is None
                        else scope.stable.budget.input_fraction
                    )
                    if learning.generation_started_at is not None:
                        learning.generation_dispatches += 1
                        learning.foreground_started_at = now
                        if (
                            scope.task.foreground_endpoint is None
                            or scope.task.foreground_endpoint.stable_key
                            != endpoint.stable_key
                        ):
                            learning.endpoint_unattributed = True
                    if pending is None and learning.tail_evidence_started:
                        learning.tail_evidence = _merge_tail_evidence(
                            learning.tail_evidence, dispatched_tail_evidence,
                        )
                        if learning.tail_evidence is not None and snapshot.seal_binding is not None:
                            state = snapshot.seal_binding.prefix.state
                            if state.parent is not None:
                                learning.tail_prefix = state.parent, len(state.frames)
                    elif pending is not None and learning.foreground_dispatch_adoption_proven:
                        learning.foreground_dispatch_repeated_tail = _repeated_tail_evidence(
                            pending.before_tail_evidence, dispatched_tail_evidence,
                        )
                if not active:
                    if (
                        learning.foreground_started_at is not None
                        and learning.generation_started_at is not None
                    ):
                        learning.generation_active_seconds += max(0, min(now, learning.blocked_at or now) - max(
                            learning.foreground_started_at, learning.generation_started_at))
                        learning.foreground_started_at = None
                    dispatched_endpoint = learning.foreground_dispatch_endpoint
                    proven = learning.foreground_dispatch_adoption_proven
                    input_fraction = learning.foreground_dispatch_input_fraction
                    repeated_tail = learning.foreground_dispatch_repeated_tail
                    learning.foreground_dispatch_endpoint = None
                    learning.foreground_dispatch_adoption_proven = False
                    learning.foreground_dispatch_input_fraction = None
                    learning.foreground_dispatch_repeated_tail = None
                    if usage is not None and dispatched_endpoint is not None:
                        current_usage = _cache_usage(usage)
                        pending = learning.pending_adoption
                        if (
                            pending is not None
                            and proven
                            and pending.foreground_endpoint.stable_key
                            == dispatched_endpoint.stable_key
                        ):
                            adoption = AdoptionObservation(
                                settlement_id=sha256_jcs({
                                    "kind": "compaction-adoption:v2",
                                    "session_id": owner.session_id,
                                    "thread_id": owner.thread_id,
                                    "candidate_id": pending.candidate_id,
                                }),
                                policy_snapshot_id=pending.policy_snapshot.snapshot_id,
                                foreground_endpoint=pending.foreground_endpoint,
                                summarizer_endpoint=pending.summarizer_endpoint,
                                repeated_tail=repeated_tail,
                                before_usage=pending.before_usage,
                                after_usage=current_usage,
                                summary_input_tokens=pending.summary_input_tokens,
                                summary_output_tokens=pending.summary_output_tokens,
                                applied_input_fraction=input_fraction,
                            )
                            learning.pending_adoption = None
                        learning.last_foreground_usage = current_usage
        except Exception as error:  # noqa: BLE001 — 观测解析错误不得改变模型调用结果。
            report_failure(error, detail="压缩前台观测解析失败，本次指标保持 unknown")
            return
        if adoption is not None:
            self.record_observation(adoption)

    def note_adoption(
        self,
        owner: MutationIntentOwner,
        candidate: FrozenCompactionRange,
    ) -> None:
        """只登记真实采用；首个包含摘要且成功的前台派发负责最终结算。"""
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if (
                scope is None
                or scope.task.task_id != candidate.task_id
                or (candidate.session_id, candidate.thread_id)
                != (owner.session_id, owner.thread_id)
            ):
                return
            task = scope.task
            learning = scope.learning
            snapshot = task.policy_snapshot
            foreground = task.foreground_endpoint
            summarizer = task.actual_summarizer_endpoint
            if snapshot is None or foreground is None or summarizer is None:
                return
            if (
                learning.endpoint_unattributed
                or task.summarizer_endpoint is None
                or task.summarizer_endpoint.stable_key != summarizer.stable_key
            ):
                return
            if learning.adoption_candidate_id is not None:
                return
            excluded_item_ids = frozenset(ref.ref_id for ref in candidate.refs)
            before_tail_evidence = (
                tuple(sorted(learning.tail_evidence.items()))
                if task.excluded_item_ids == excluded_item_ids
                and learning.tail_evidence is not None
                else None
            )
            learning.tail_evidence_started = False
            learning.tail_evidence = None
            learning.tail_prefix = None
            learning.foreground_dispatch_repeated_tail = None
            learning.adoption_candidate_id = candidate.candidate_id
            learning.pending_adoption = _PendingAdoption(
                candidate_id=candidate.candidate_id,
                summary_item_id=f"item-summary-{candidate.candidate_id}",
                policy_snapshot=snapshot,
                foreground_endpoint=foreground,
                summarizer_endpoint=summarizer,
                before_usage=learning.last_foreground_usage or CacheUsage(),
                excluded_item_ids=excluded_item_ids,
                before_tail_evidence=before_tail_evidence,
                summary_input_tokens=(
                    learning.summary_input_tokens
                    if learning.summary_usage_observed
                    else None
                ),
                summary_output_tokens=(
                    learning.summary_output_tokens
                    if learning.summary_usage_observed
                    else None
                ),
            )

    def mark_blocking(self, owner: MutationIntentOwner) -> None:
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if scope is not None and scope.learning.blocked_at is None:
                scope.learning.blocked_at = time.monotonic()
                scope.learning.blocked_input_tokens = (
                    None
                    if scope.stable.budget is None
                    else scope.stable.budget.estimate.input_tokens
                )

    def settle_generation(self, handle: BackgroundTaskHandle) -> None:
        """ready 发布后读取同一周期数值；没有足够资格只记录排除原因。"""
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        now = time.monotonic()
        owner = MutationIntentOwner(handle.session_id, handle.thread_id)
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            if (scope is None or scope.task.task_id != handle.task_id or scope.task.policy_snapshot is None
                    or scope.learning.generation_started_at is None or scope.stable.budget is None):
                return
        try:
            namespace = CompactionTaskHandler.descriptor_input(handle.descriptor)[1]
            applicability = self._saver._storage.compactions.applicability(
                handle.session_id,
                handle.thread_id,
                handle.task_id,
                checkpoint_ns=namespace,
            )
        except Exception as error:  # noqa: BLE001 — 可观测性故障不能把已发布 ready 改成任务失败。
            report_failure(error, detail="压缩时机适用性核验失败，本周期不学习")
            return
        with self._scope_lock:
            if (
                self._preparation_scopes.get(owner) is not scope
                or scope.task.task_id != handle.task_id
                or scope.task.policy_snapshot is None
                or scope.learning.generation_started_at is None
                or scope.stable.budget is None
            ):
                return
            task = scope.task
            learning = scope.learning
            end = learning.blocked_at or now
            duration = max(0, end - learning.generation_started_at)
            active = learning.generation_active_seconds
            if learning.foreground_started_at is not None:
                active += max(0, end - max(learning.foreground_started_at, learning.generation_started_at))
            budget = scope.stable.budget
            end_tokens = learning.blocked_input_tokens if learning.blocked_at is not None else budget.estimate.input_tokens
            growth = (None if end_tokens is None or learning.generation_input_tokens is None
                      else max(0, end_tokens - learning.generation_input_tokens))
            exclusion = (
                "endpoint_unattributed"
                if learning.endpoint_unattributed
                else "range_invalid"
                if applicability is not None
                else "unknown_capacity"
                if growth is None
                else None
            )
            basis = task.policy_snapshot
            preparation_started = learning.preparation_started_at
            observation = TimingObservation(
                settlement_id=sha256_jcs({"kind": "compaction-timing:v1", "task_id": handle.task_id}),
                basis=basis.timing, automatic_background=task.automatic,
                complete_applicable_result=applicability is None,
                foreground_dispatches=learning.generation_dispatches, growth_tokens=growth or 0,
                effective_budget_tokens=budget.capacity.input_budget_tokens,
                idle_fraction=max(0.0, min(1.0, 1 - active / duration)) if duration else 1.0,
                blocked=learning.blocked_at is not None,
                preparation_duration_ms=0 if preparation_started is None else int(
                    max(0, learning.generation_started_at - preparation_started) * 1000
                ),
                generation_duration_ms=int(duration * 1000),
                foreground_blocked_ms=0 if learning.blocked_at is None else int((now - learning.blocked_at) * 1000),
                exclusion_reason=exclusion,
            )
            learning.generation_started_at = None
            learning.preparation_started_at = None
            learning.blocked_at, learning.blocked_input_tokens = None, None
        self.record_observation(observation)

    async def release_thread(self, session_id: str, thread_id: str, _generation: int) -> None:
        with self._scope_lock:
            self._preparation_scopes.pop(MutationIntentOwner(session_id, thread_id), None)

    def status(self, owner: MutationIntentOwner) -> dict[str, object]:
        """查询不恢复任务、不读结果正文，也不把展示状态写成另一份业务事实。"""
        configured_policy, enabled = self.policy()
        with self._scope_lock:
            scope = self._preparation_scopes.get(owner)
            policy = configured_policy if scope is None else scope.policy
            frozen_task_policy = (
                None if scope is None or scope.task.policy_snapshot is None
                else scope.task.policy_snapshot.model_dump(mode="json")
            )
        candidate = self._saver._storage.compactions.current_status(owner.session_id, owner.thread_id)
        if candidate is not None:
            handle = self._registry.get_handle(owner.session_id, candidate["task_id"])
            if handle is not None:
                candidate = {**candidate, "task_status": handle.status, "task_note": handle.metadata.get("status_note")}
        return {"session_id": owner.session_id, "thread_id": owner.thread_id, "automatic": enabled,
                "policy": policy.model_dump(mode="json"),
                "effective_prepare_fraction": policy.prepare_fraction,
                "configured_policy": configured_policy.model_dump(mode="json"),
                "frozen_task_policy": frozen_task_policy, "candidate": candidate}

    async def observe_progress(self, owner: MutationIntentOwner) -> AsyncIterator[ThreadCompactionStatusDTO]:
        """先订阅原提交信号再读元数据，断线后直接恢复当前状态。"""
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        previous = None
        async with aclosing(self._registry.changes(
            owner.session_id, thread_id=owner.thread_id, kind=CompactionTaskHandler.kind,
        )) as changes:
            async for _ in changes:
                async with self._sessions.session_read_admission(owner.session_id):
                    progress = await run_sync_shielded(self._progress, owner)
                # 重启后沿原 holder 结算，不自动重放遗留摘要。
                if (previous is None and progress.status in {"scheduled", "generating"}
                        and await self._registry.recover_derived_thread(owner.session_id, owner.thread_id)):
                    async with self._sessions.session_read_admission(owner.session_id):
                        progress = await run_sync_shielded(self._progress, owner)
                if progress != previous:
                    previous = progress
                    yield progress

    def notify_progress(self, owner: MutationIntentOwner) -> None:
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        try:
            self._registry.notify_change(owner.session_id, owner.thread_id, CompactionTaskHandler.kind)
        except Exception as error:  # noqa: BLE001 — 状态通知不能改写原请求的执行结果。
            report_failure(error, detail="压缩状态通知失败")

    def notice_is_failed(self, session_id: str, thread_id: str, source: str) -> bool:
        task_id, separator, attempt = source.rpartition(":")
        if not separator or not attempt.isascii() or not attempt.isdecimal():
            return False
        handle = self._registry.get_handle(session_id, task_id)
        return bool(handle is not None and handle.thread_id == thread_id
                    and handle.task_name == "context_compaction" and handle.status == "failed"
                    and str(handle.fencing_token) == attempt
                    and (task_id.startswith(IDLE_COMPACTION_CANDIDATE_PREFIX)
                         or self._saver._storage.compactions.is_manual_task(session_id, thread_id, task_id)))

    def _progress(self, owner: MutationIntentOwner) -> ThreadCompactionStatusDTO:
        progress = ThreadCompactionStatusDTO(session_id=owner.session_id, thread_id=owner.thread_id, status="idle")
        with self._scope_lock:
            waiting = self._foreground_waits.get(owner)
        if waiting is not None:
            waiting_task_id, active_status = waiting
            handle = self._registry.get_handle(owner.session_id, waiting_task_id)
            if handle is not None and handle.status in {"pending", "running"}:
                status = "waiting" if handle.status == "pending" and active_status != "preparing_idle" else active_status
                return ThreadCompactionStatusDTO(session_id=owner.session_id, thread_id=owner.thread_id,
                                                 status=status, task_id=waiting_task_id)
            if active_status != "preparing_idle":
                # 必要压缩由当前执行终态报告，重试期间不重复报手动任务错误。
                return progress
        candidate = self._saver._storage.compactions.current_status(owner.session_id, owner.thread_id, observable=True)
        if candidate is None or candidate["status"] == "applied":
            return progress
        task_id = cast(str, candidate["task_id"])
        handle = self._registry.get_handle(owner.session_id, task_id)
        if handle is None:
            raise RuntimeError(f"compaction-task-unavailable: 摘要候选缺少原后台任务 {task_id}")
        if task_id.startswith(IDLE_COMPACTION_CANDIDATE_PREFIX) and handle.status != "failed":
            return progress
        error = None
        if handle.status == "failed":
            state = "failed"
            error = str(handle.metadata.get("status_note") or candidate["reason"] or "摘要生成失败")
        elif candidate["status"] == "ready":
            state = "ready"
        elif handle.status == "pending":
            state = "scheduled"
        elif handle.status == "running":
            state = "generating"
        else:
            return progress
        return ThreadCompactionStatusDTO(session_id=owner.session_id, thread_id=owner.thread_id,
                                         task_id=task_id, status=state, error=error, attempt=handle.fencing_token)

    def source_item_ids(self, owner: MutationIntentOwner, *, checkpoint_ns: str = "") -> tuple[str, ...]:
        """只冻结最新用户输入之前的闭合历史；工具配对仍由共同边界 owner 验证。"""
        with self._saver._context_reader.open_snapshot(owner.session_id, owner.thread_id, checkpoint_ns) as snapshot:
            items = self._saver._storage.checkpoints.committed_context_items(snapshot, predecessor=None, include_pending_notices=False)
        return tuple(item.item_id for item in compaction_history_items(items))

    async def request_application(self, handle: BackgroundTaskHandle) -> BackgroundTaskHandle:
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        namespace = CompactionTaskHandler.descriptor_input(handle.descriptor)[1]
        await run_sync_shielded(
            self._saver._storage.compactions.request_application, handle.session_id, handle.thread_id,
            handle.task_id, checkpoint_ns=namespace,
        )
        self.notify_progress(MutationIntentOwner(handle.session_id, handle.thread_id))
        current = self._registry.get_handle(handle.session_id, handle.task_id)
        if current is None or current.status not in {*ACTIVE_BACKGROUND_TASK_STATUSES, "completed"}:
            raise RuntimeError(f"compaction-generation-failed: 手动请求未受理，task={handle.task_id}, "
                               f"status={None if current is None else current.status}, "
                               f"detail={None if current is None else current.metadata.get('status_note')}")
        return current

    def ready(self, owner: MutationIntentOwner, *, checkpoint_ns: str = "",
              include_automatic: bool = True, idle_boundary_id: str | None = None) -> ReadyCompactionCandidate | None:
        return self._saver._storage.compactions.latest_ready(
            owner.session_id, owner.thread_id, checkpoint_ns=checkpoint_ns, include_automatic=include_automatic,
            idle_boundary_id=idle_boundary_id,
        )

    def _in_flight(self, owner: MutationIntentOwner) -> BackgroundTaskHandle | None:
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        return next((handle for handle in self._registry.active_derived_handles(owner.session_id, owner.thread_id)
                     if handle.descriptor.kind == CompactionTaskHandler.kind), None)

    def read_history(self, owner: MutationIntentOwner, *, line_offset: int = 1, limit: int = 200) -> str:
        return self._saver._storage.compactions.read_history(owner.session_id, owner.thread_id, line_offset=line_offset, limit=limit)

    async def prepare_idle(
        self, period: ThreadIdlePeriod, *, item_ids: Sequence[str], checkpoint_ns: str,
        target: Mapping[str, object], expected_view_id: str | None, execution_id: str | None = None,
        deadline: datetime | None = None,
    ) -> BackgroundTaskHandle | None:
        if self.idle is None:
            raise RuntimeError("静默摘要缺少 Workspace 活动 owner")
        if expected_view_id is None:
            raise RuntimeError("静默摘要的替换范围缺少已提交上下文视图")
        if execution_id is not None and not await run_sync_shielded(self.idle.claim_for_execution, period, execution_id):
            return None
        plan = await run_sync_shielded(self.idle.generation_plan, period)
        if plan is None:
            return None
        return await self.request(
            MutationIntentOwner(period.session_id, period.thread_id), agent_id=period.agent_id,
            model_plan=plan, item_ids=item_ids, checkpoint_ns=checkpoint_ns,
            target_constraint=target, idle_boundary_id=period.boundary_id,
            expected_view_id=expected_view_id,
            deadline=deadline,
        )

    async def observe_idle_result(self, handle: BackgroundTaskHandle) -> None:
        """按原结果变更通知等待当前可选摘要，保留它的排队顺序。"""
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        owner = MutationIntentOwner(handle.session_id, handle.thread_id)
        ref, namespace, _ = CompactionTaskHandler.descriptor_input(handle.descriptor)
        candidates = self._saver._storage.compactions
        frozen = (await run_sync_shielded(
            candidates.read_task_input, handle.session_id, handle.thread_id, ref, checkpoint_ns=namespace,
        )).frozen
        with self._scope_lock:
            self._foreground_waits[owner] = (handle.task_id, "preparing_idle")
        try:
            self.notify_progress(owner)
            async with aclosing(self._registry.changes(
                handle.session_id, thread_id=handle.thread_id, kind=CompactionTaskHandler.kind,
            )) as changes:
                async for _ in changes:
                    if await run_sync_shielded(
                        candidates.read_result, handle.session_id, handle.thread_id, frozen.candidate_id,
                        checkpoint_ns=namespace,
                    ) is not None:
                        return
                    current = self._registry.get_handle(handle.session_id, handle.task_id)
                    if current is None or current.status not in ACTIVE_BACKGROUND_TASK_STATUSES:
                        raise RuntimeError(f"compaction-generation-failed: task={handle.task_id}")
        finally:
            with self._scope_lock:
                self._foreground_waits.pop(owner, None)
            self.notify_progress(owner)

    def cancel_idle(self, period: ThreadIdlePeriod) -> None:
        self._registry.cancel_derived_soon(period.session_id, idle_compaction_candidate_id(period.boundary_id))

    async def prepare_idle_at_deadline(self, period: ThreadIdlePeriod) -> None:
        from app.runtime.provider_model import provider_model_capacity

        owner = MutationIntentOwner(period.session_id, period.thread_id)
        async with self._sessions.session_read_admission(owner.session_id):
            selection = await self._sessions.thread_selection(owner.session_id, owner.thread_id)
            if selection.agent_id != period.agent_id or selection.archived_at or selection.session_archived_at:
                return
            view_id = await run_sync_shielded(
                self._saver._storage.storage.idle_compaction_prefix_view, owner.session_id, owner.thread_id,
            )
            if view_id is None:
                return
            model = self._config.get_model_plan(period.agent_id, selection.model_plan_id, preferred_only=True)["models"][0]
            capacity = provider_model_capacity(model)
            if not capacity.capacity_known or capacity.cannot_fit:
                return
            item_ids = await run_sync_shielded(self.source_item_ids, owner)
        if item_ids:
            policy, _ = self.policy()
            await self.prepare_idle(
                period, item_ids=item_ids, checkpoint_ns="", expected_view_id=view_id,
                target={"capacity": capacity.model_dump(mode="json"),
                        "policy": policy.model_dump(mode="json", exclude={"prepare_fraction"})},
            )

    async def request(
        self, owner: MutationIntentOwner, *, agent_id: str, item_ids: Sequence[str] | None = None,
        model_plan: Mapping[str, object],
        deadline: datetime | None = None,
        checkpoint_ns: str = "", foreground: bool = False, manual: bool = False,
        predecessor_candidate_id: str | None = None, target_constraint: Mapping[str, object] | None = None,
        initial_sources: tuple[ContextContribution, ...] = (), initial_tool_set: ToolSetSnapshot | None = None,
        idle_boundary_id: str | None = None,
        expected_view_id: str | None = None,
    ) -> BackgroundTaskHandle | None:
        """先沿原 registry 裁决额度，再冻结唯一计划；满载时不留下候选。"""
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        await self._registry.recover_derived_thread(owner.session_id, owner.thread_id)
        idle_task_id = None if idle_boundary_id is None else idle_compaction_candidate_id(idle_boundary_id)

        async def resolve_in_flight(active: BackgroundTaskHandle) -> tuple[bool, BackgroundTaskHandle | None]:
            if idle_task_id is not None:
                return True, active if active.task_id == idle_task_id else None
            if active.task_id.startswith(IDLE_COMPACTION_CANDIDATE_PREFIX):
                if not (foreground or manual):
                    return True, None
                # 退出派生准入后再取消原任务；必要或手动压缩可接手该槽位。
                await self._registry.cancel(owner.session_id, active.task_id)
                return False, None
            handle = await self._registry.promote_derived(owner.session_id, active.task_id) if foreground else active
            return True, await self.request_application(handle) if manual else handle

        if (active := self._in_flight(owner)) is not None:
            resolved, handle = await resolve_in_flight(active)
            if resolved:
                return handle
        ids = tuple(item_ids) if item_ids is not None else await run_sync_shielded(self.source_item_ids, owner, checkpoint_ns=checkpoint_ns)
        if not ids:
            return None
        # 常规准备复用同一容量和策略下的提案；前台重压缩时另核对保留输入。
        target_hash = None if target_constraint is None else sha256_jcs({
            **{key: target_constraint[key] for key in ("capacity", "policy")},
            **({"idle_boundary_id": idle_boundary_id} if idle_boundary_id is not None else {}),
        })
        if target_constraint is None:
            # 手动入口没有主请求预算；不构造虚假的容量约束。
            target_constraint = {"capacity": {}, "policy": self._config.get_compaction_policy().model_dump(
                mode="json", exclude={"prepare_fraction"},
            )}
        # 与共同派生提交相同的有界操作上限；调用方可传更早的实际请求期限。
        absolute = compaction_deadline(deadline) if foreground else (
            deadline if deadline is not None else datetime.now(UTC) + timedelta(seconds=300)
        )
        task_id = idle_task_id if idle_task_id is not None else f"compaction-{create_uuid_hex()}"
        candidates = self._saver._storage.compactions
        model_hash = sha256_jcs(model_plan["models"])
        predecessor = None
        if predecessor_candidate_id is not None:
            predecessor = await run_sync_shielded(
                candidates.read, owner.session_id, owner.thread_id, predecessor_candidate_id,
                checkpoint_ns=checkpoint_ns,
            )
            if foreground and predecessor.predecessor is not None and compaction_selection_ids(predecessor, ids) == ids:
                # 已模拟过同范围的二次摘要，由调用方报告当前预算不足。
                return None
            retained_tokens = target_constraint.get("retained_input_tokens")
            if (type(retained_tokens) is int and target_hash == predecessor.target_constraint_hash
                    and model_hash == predecessor.model_config_hash):
                original = self._registry.get_handle(owner.session_id, predecessor.task_id)
                if original is None:
                    raise RuntimeError("compaction-task-unavailable: 前序摘要缺少原后台任务")
                ref, namespace, _ = CompactionTaskHandler.descriptor_input(original.descriptor)
                previous = await run_sync_shielded(
                    candidates.read_task_input, owner.session_id, owner.thread_id, ref, checkpoint_ns=namespace,
                )
                previous_tokens = (previous.target_constraint or {}).get("retained_input_tokens")
                if type(previous_tokens) is int and retained_tokens > previous_tokens:
                    # 只有已证实的前台剩余预算收窄才细化目标身份，避免重复生成同范围摘要。
                    target_hash = sha256_jcs({"target": target_hash, "retained_input_tokens": retained_tokens})
        proposal = await run_sync_shielded(candidates.existing_proposal, owner.session_id, owner.thread_id, ids,
                                          model_config_hash=model_hash, target_constraint_hash=target_hash, checkpoint_ns=checkpoint_ns)
        if proposal is not None:
            original = self._registry.get_handle(owner.session_id, proposal.task_id)
            if original is None:
                raise RuntimeError("compaction-task-unavailable: 已冻结提案缺少原后台任务")
            if not manual or original.status != "failed":
                return await self.request_application(original) if manual else original
            from app.agents.summarization.generation import MAX_DERIVED_CALLS

            calls, _failures, retryable = await run_sync_shielded(candidates.call_usage, proposal)
            if calls < MAX_DERIVED_CALLS and retryable and await run_sync_shielded(
                candidates.applicability, owner.session_id, owner.thread_id, proposal.candidate_id, checkpoint_ns=checkpoint_ns,
            ) is None:
                handle = await self._registry.retry_derived(owner.session_id, original.task_id, deadline=compaction_deadline(absolute), validate=self._validate_retry)
                return await self.request_application(handle)
            # 只有这次显式手动操作可发起新评估；普通 prepare 始终观察原失败事实。
        if predecessor is None and idle_task_id is None:
            predecessor = await run_sync_shielded(
                candidates.reusable_prefix, owner.session_id, owner.thread_id, ids, checkpoint_ns=checkpoint_ns,
            )
        same_range = predecessor is not None and (compaction_selection_ids(predecessor, ids) == ids or ids == (f"item-summary-{predecessor.candidate_id}",))
        if same_range and predecessor is not None and predecessor.model_config_hash == model_hash and target_hash in (None, predecessor.target_constraint_hash):
            previous_handle = self._registry.get_handle(owner.session_id, predecessor.task_id)
            if previous_handle is None:
                raise RuntimeError("compaction-task-unavailable: 可复用候选缺少原后台任务")
            return await self.request_application(previous_handle) if manual else previous_handle
        if same_range and predecessor is not None and predecessor.predecessor is not None:
            raise RuntimeError("compaction-successor-exhausted: 同范围已有一次二级缩减，不能重复生成")

        @asynccontextmanager
        async def freeze(existing: BackgroundTaskHandle | None) -> AsyncIterator[BackgroundTaskDescriptor]:
            if existing is not None:
                yield existing.descriptor
                return
            if (active := self._in_flight(owner)) is not None:
                raise _CompactionInFlight(active)
            latest = await run_sync_shielded(candidates.existing_proposal, owner.session_id, owner.thread_id, ids,
                model_config_hash=model_hash, target_constraint_hash=target_hash, checkpoint_ns=checkpoint_ns)
            if latest is not None and (proposal is None or latest.task_id != proposal.task_id):
                merged = self._registry.get_handle(owner.session_id, latest.task_id)
                if merged is None:
                    raise RuntimeError("compaction-task-unavailable: 并发受理提案缺少原后台任务")
                raise _CompactionInFlight(merged)
            frozen = None
            try:
                async with self._sessions.session_read_admission(owner.session_id):
                    frozen = await run_sync_shielded(
                        candidates.freeze, owner.session_id, owner.thread_id, candidate_id=task_id, task_id=task_id,
                        item_ids=ids, model_config_hash=model_hash, checkpoint_ns=checkpoint_ns,
                        predecessor_candidate_id=None if predecessor is None else predecessor.candidate_id,
                        target_constraint_hash=target_hash,
                        expected_view_id=expected_view_id,
                        initial_sources=initial_sources,
                    )
                    output_policies = self._resolve_output_policies(owner, model_plan) if idle_task_id is None else {}
                    frozen_target_constraint = {
                        **target_constraint,
                        **({"idle_boundary_id": idle_boundary_id} if idle_boundary_id is not None else {}),
                        "output_policies": {
                            key: snapshot.model_dump(mode="json")
                            for key, snapshot in output_policies.items()
                        },
                    }
                    ref = await run_sync_shielded(candidates.save_task_input, FrozenCompactionTaskInput(
                        frozen, model_plan, absolute, frozen_target_constraint,
                        initial_sources=initial_sources, initial_tool_set=initial_tool_set))
                    if idle_task_id is None:
                        self.note_background(
                            owner,
                            task_id,
                            output_policies=output_policies,
                            automatic=not manual,
                            frozen=frozen,
                        )
                yield BackgroundTaskDescriptor(kind=CompactionTaskHandler.kind, version=CompactionTaskHandler.version,
                    payload={"input_ref": cast(JsonValue, ref.to_dict()), "checkpoint_ns": checkpoint_ns, "deadline": absolute.isoformat()})
            except BaseException:
                if frozen is not None and self._registry.get_handle(owner.session_id, task_id) is None:
                    await run_cleanup_shielded(lambda: run_sync_shielded(
                        candidates.discard, owner.session_id, owner.thread_id, task_id,
                        reason="task-not-accepted", checkpoint_ns=checkpoint_ns,
                    ))
                raise
        while True:
            try:
                handle = await self._registry.spawn_derived(session_id=owner.session_id, thread_id=owner.thread_id,
                    agent_id=agent_id, task_id=task_id, descriptor=freeze, foreground=foreground)
            except CompactionSourceChanged:
                if idle_task_id is not None or foreground or manual:
                    raise
                # 观察旧选集时已有候选被采用，下一次真实封存会接管新视图的预算。
                return None
            except _CompactionInFlight as merged:
                active = merged.handle
            else:
                if handle is not None:
                    return await self.request_application(handle) if manual else handle
                # 注册器可能在调用冻结函数之前因额度满而拒绝。
                active = self._in_flight(owner)
                if active is None:
                    raise RuntimeError("compaction-capacity-exhausted: 派生任务额度已满，未受理压缩")
            resolved, handle = await resolve_in_flight(active)
            if resolved:
                return handle

    async def wait(self, handle: BackgroundTaskHandle, *, deadline: datetime | None = None) -> tuple[FrozenCompactionRange, FrozenSummaryResult]:
        """阻断请求只提升并等待同 task；取消只传给本请求实际等待的任务。"""
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        owner = MutationIntentOwner(handle.session_id, handle.thread_id)
        absolute = compaction_deadline(deadline)
        handle = await self._registry.promote_derived(handle.session_id, handle.task_id)
        ref, namespace, _first_deadline = CompactionTaskHandler.descriptor_input(handle.descriptor)
        value = await run_sync_shielded(self._saver._storage.compactions.read_task_input,
            handle.session_id, handle.thread_id, ref, checkpoint_ns=namespace)
        frozen = value.frozen
        with self._scope_lock:
            self._foreground_waits[owner] = (
                handle.task_id, "recompressing" if frozen.predecessor is not None else "compressing",
            )
        try:
            self.notify_progress(owner)
            while True:
                result = await run_sync_shielded(self._saver._storage.compactions.read_result,
                    handle.session_id, handle.thread_id, frozen.candidate_id, checkpoint_ns=namespace)
                if result is not None:
                    return frozen, result
                current = self._registry.get_handle(handle.session_id, handle.task_id)
                if (current is not None and current.status == "failed"
                        and not handle.task_id.startswith(IDLE_COMPACTION_CANDIDATE_PREFIX)):
                    handle = await self._registry.retry_derived(handle.session_id, handle.task_id, deadline=absolute, validate=self._validate_retry)
                    continue
                if current is None or current.status not in ACTIVE_BACKGROUND_TASK_STATUSES:
                    raise RuntimeError(f"compaction-generation-failed: task={handle.task_id}, "
                                       f"status={None if current is None else current.status}, "
                                       f"detail={None if current is None else current.metadata.get('status_note')}")
                if datetime.now(UTC) >= absolute:
                    await self._registry.cancel(handle.session_id, handle.task_id)
                    raise TimeoutError("compaction-deadline-exceeded: 等待摘要任务超过本次前台操作期限")
                if datetime.now(UTC) >= CompactionTaskHandler.deadline(current):
                    await self._registry.recover_derived_thread(handle.session_id, handle.thread_id)
                    raise TimeoutError("compaction-deadline-exceeded: 等待摘要任务超过本次 attempt 期限")
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            await run_cleanup_shielded(lambda: self._registry.cancel(handle.session_id, handle.task_id))
            raise
        finally:
            with self._scope_lock:
                self._foreground_waits.pop(owner, None)
            self.notify_progress(owner)

    def _validate_retry(self, handle: BackgroundTaskHandle) -> None:
        from app.agents.summarization.generation import MAX_DERIVED_CALLS
        from app.services.orchestration.background_work.compaction import (
            CompactionTaskHandler,
        )

        ref, namespace, _first_deadline = CompactionTaskHandler.descriptor_input(handle.descriptor)
        candidates = self._saver._storage.compactions
        frozen = candidates.read_task_input(handle.session_id, handle.thread_id, ref, checkpoint_ns=namespace).frozen
        calls, _failures, retryable = candidates.call_usage(frozen)
        if calls >= MAX_DERIVED_CALLS or not retryable or candidates.applicability(handle.session_id, handle.thread_id, frozen.candidate_id,
                                                   checkpoint_ns=namespace) is not None:
            raise RuntimeError(
                "compaction-retry-unavailable: 摘要任务无法自动补尝试，"
                f"原任务原因={handle.metadata.get('status_note')}"
            )
