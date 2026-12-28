"""把本次 Execution/ModelCall 冻结的 AGENTS 语义链交给唯一 CSM owner。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from app.core.resource_uri import gateway_agent_spec_display_uri
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hashing import contribution_content_hash
from app.domain.itemized.plans.contributions import ContextContribution, SourceBinding
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.services.business.resource_derivations.agents import (
    WORKSPACE_AGENTS_RESOURCE_ID,
    WORKSPACE_AGENTS_SOURCE_ID,
    agents_content,
)
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    UserInstructions,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.activation_context import (
    ABSENT_SOURCE,
    ReadAppliedSource,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceRebuildState,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    render_source_change,
    source_content_hash,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDelta,
    ContextSourceDescriptor,
    HistoricalSourceFrame,
    PendingContextSourceBatch,
    full_source_id,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.assembly.reader import (
        AppliedSourceVersion,
    )


WORKSPACE_AGENTS = ContextSourceDescriptor(
    source_id=WORKSPACE_AGENTS_SOURCE_ID, source_kind="workspace_agents", name="AGENTS.md",
    description="当前工作区已登记的 AGENTS 指令链", internal_locator=WORKSPACE_AGENTS_RESOURCE_ID,
    root_placement="root_eligible", inactive_revision=ABSENT_SOURCE[1],
)


def recover_agents_history(
    descriptor: ContextSourceDescriptor, versions: tuple[tuple[AppliedSourceVersion, object], ...],
    *, promote_first: bool = False,
) -> tuple[HistoricalSourceFrame, ...]:
    """资源正文按原版本读取，重建的每段模型输入由原贡献哈希验证。"""
    frames: list[HistoricalSourceFrame] = []
    for version, payload in versions:
        if version.root_placement != descriptor.root_placement or version.kind not in {"notice", "prompt"}:
            raise RuntimeError("source-cut-frontier-conflict: AGENTS 历史来源角色不一致")
        content = agents_content(payload)
        if promote_first and not frames:
            if descriptor.root_placement != "root_eligible" or not content:
                raise RuntimeError("source-cut-frontier-conflict: 无法提升摘要所需的来源基准")
            version = version._replace(
                contribution_id=full_source_id(descriptor.source_id, version.revision), kind="prompt",
                content_hash=contribution_content_hash("prompt", content),
            )
        if version.kind == "prompt" and frames:
            raise RuntimeError("source-cut-frontier-conflict: AGENTS 历史缺少唯一完整基准")
        body = content
        operation = "activate"
        if not frames and version.kind == "notice" and version.revision == descriptor.inactive_revision:
            _, body = render_source_change(descriptor, version.revision, content, None, None)
            operation = "update"
        if frames:
            previous = frames[-1]
            kind, body = render_source_change(
                descriptor, version.revision, content, previous.contribution.source_revision, previous.content,
            )
            operation = "update" if kind == "delta" else "replace"
        contribution = ContextContribution(
            contribution_id=version.contribution_id, source_kind=descriptor.source_kind,
            source_revision=version.revision, contribution_kind=version.kind, body=body,
            content_hash=version.content_hash, source_binding=SourceBinding(source_ref=descriptor.source_id),
            root_placement=descriptor.root_placement,
        )
        frames.append(HistoricalSourceFrame(contribution, version.after_item_id, content, operation))
    return tuple(frames)


def reconcile_agents_cut(
    batch: PendingContextSourceBatch, history: tuple[HistoricalSourceFrame, ...], transition_id: str,
) -> PendingContextSourceBatch:
    """控制回执仍以原 CAS 为准，模型只需看切点到当前的净变化。"""
    source = next(s for s in batch.sources if s.descriptor.source_id == WORKSPACE_AGENTS_SOURCE_ID)
    baseline = history[-1]
    deltas = [d for d in batch.deltas if d.source_id != WORKSPACE_AGENTS_SOURCE_ID]
    if source.content != baseline.content:
        revision = baseline.contribution.source_revision
        _, body = render_source_change(source.descriptor, source.revision, source.content, revision, baseline.content)
        existing = next((d for d in batch.deltas if d.source_id == WORKSPACE_AGENTS_SOURCE_ID
                         and d.kind == "delta" and d.content == body and d.previous_revision == revision), None)
        deltas.append(replace(existing, inherited_base=(revision, baseline.content)) if existing else ContextSourceDelta(
            source_id=WORKSPACE_AGENTS_SOURCE_ID, source_name=source.descriptor.name,
            source_kind=source.descriptor.source_kind, revision=source.revision,
            previous_revision=source.applied_revision, content=body, content_hash=source_content_hash(body),
            kind="delta", update_key=transition_id, inherited_base=(revision, baseline.content),
        ))
    return replace(batch, deltas=tuple(deltas), sources=tuple(
        replace(item, history=history) if item is source else item for item in batch.sources
    ))


def read_frozen_agents_md_chain(
    activation: ResourceActivationSnapshotRef,
    read_payload: Callable[[ResourceActivationSnapshotRef, ResourceProvenanceRef], object],
) -> tuple[str, str] | None:
    bindings = tuple(binding for binding in activation.bindings if binding.resource_id == WORKSPACE_AGENTS_RESOURCE_ID)
    if not bindings:
        return None
    if len(bindings) != 1:
        raise ValueError("resource-activation-snapshot-conflict: AGENTS chain binding 不唯一")
    binding = bindings[0]
    if (binding.resource_kind, binding.facet, binding.display_uri, binding.availability) != (
        "workspace_agents", "chain", None, "available",
    ):
        raise ValueError("resource-activation-snapshot-conflict: AGENTS chain binding 非法")
    return binding.revision, agents_content(read_payload(activation, binding))


def install_frozen_agents_md_chain(
    manager: ContextSourceManager,
    chain: tuple[str, str] | None,
    read_committed_source: ReadAppliedSource,
    *,
    rebuild: ContextSourceRebuildState | None,
    inherit: bool,
) -> dict[str, tuple[str, str]]:
    """读取快照释放后再登记观察，历史基准只按已应用版本恢复。"""
    if chain is None:
        if any(source.source_id == WORKSPACE_AGENTS_SOURCE_ID for source in manager.descriptors()):
            raise RuntimeError("resource-activation-snapshot-conflict: 冻结快照缺少 AGENTS chain")
        return {}
    current_revision, content = chain
    descriptor = WORKSPACE_AGENTS
    manager.register(descriptor, tracking_status="tracked", rebuild=rebuild)

    def read_prior(revision: str) -> str | None:
        if current_revision == revision:
            return content
        committed = read_committed_source(descriptor, revision)
        return None if committed is None else agents_content(committed[1])

    # Rewind／压缩用已裁剪的选集和本次授权的完整来源，不拿切点后的版本计算差分。
    if rebuild is None and content:
        manager.restore_committed_baseline(WORKSPACE_AGENTS_SOURCE_ID, read_prior)
    manager.observe(WORKSPACE_AGENTS_SOURCE_ID, content, revision=current_revision, rebuild=rebuild).require_tracked()
    inherited = read_committed_source(descriptor, None) if inherit else None
    if inherited is None or inherited[0] == current_revision:
        return {}
    return {WORKSPACE_AGENTS_SOURCE_ID: (inherited[0], agents_content(inherited[1]))}


USER_INSTRUCTIONS_KIND = "user_instructions"
_USER_SOURCE_PREFIX = "agents:gateway:"


def active_instruction_source(current: UserInstructions | None) -> str | None:
    if current is None or not current[0].content:
        return None
    return _USER_SOURCE_PREFIX + current[1].gateway_id


def sealed_instruction_sources(snapshot: ContextAssemblySnapshot) -> dict[str, str]:
    """只查实际选入的 root 与后续更新，历史登记不代表本次还会发送。"""
    if snapshot.seal_binding is None:
        return {}
    sources = {}
    for source in snapshot.selected_contributions:
        if source.source_kind != USER_INSTRUCTIONS_KIND:
            continue
        identity = source.source_binding.source_ref if source.source_binding else None
        if not identity or not identity.startswith(_USER_SOURCE_PREFIX):
            raise ValueError("user-instructions-invalid: 已选用户指令缺少 Gateway 来源")
        sources[identity] = source.source_revision
    seal = snapshot.seal_binding
    for frame in seal.prefix.state.source_frames:
        for ref in frame.item_refs:
            if ref.source_identity in sources:
                sources[ref.source_identity] = ref.source_revision
    return {identity: revision for identity, revision in sources.items() if revision != "instructions:inactive"}


def install_user_instructions(
    manager: ContextSourceManager, current: UserInstructions | None, rebuild: ContextSourceRebuildState | None,
) -> None:
    """每个 Gateway 独立跟踪。退出消费只撤出可发送内容，不推断原文件已删除。"""
    selected = active_instruction_source(current)
    known = manager.tracked_source_ids(USER_INSTRUCTIONS_KIND)
    if current is None and known:
        raise RuntimeError("tracked-source-unavailable: 用户指令暂时不可用，无法核实当前状态")
    for source_id in dict.fromkeys((*known, selected)):
        if source_id is None:
            continue
        gateway_id = source_id.removeprefix(_USER_SOURCE_PREFIX)
        manager.register(ContextSourceDescriptor(
            source_id=source_id, source_kind=USER_INSTRUCTIONS_KIND, name="用户 AGENTS.md",
            description="用户指令，项目内更具体的约定优先",
            internal_locator=gateway_agent_spec_display_uri(gateway_id),
            root_placement="root_eligible", replaces_retained_history=True, inactive_revision="instructions:inactive",
        ), tracking_status="tracked", rebuild=rebuild)
        if source_id == selected:
            assert current is not None and current[0].content
            view = current[0]
            manager.observe(source_id, view.content, revision=view.revision, rebuild=rebuild).require_tracked()
        else:
            manager.observe(source_id, "", revision="instructions:inactive", rebuild=rebuild).require_tracked()
