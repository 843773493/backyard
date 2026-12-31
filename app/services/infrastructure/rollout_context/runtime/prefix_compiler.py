"""从正向来源和 canonical facts 编译模型调用前缀；不读取最终请求。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Literal

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.prefix_epoch import (
    AppendedItemRef,
    EpochReason,
    PendingPrefixEpochTransition,
    ProviderProfileItemFrame,
    append_items,
    initial_epoch_state,
    open_rebuild_epoch,
)
from app.domain.itemized.epoch.root_compilation import (
    RETIRED_INSTRUCTION_SOURCE_IDS,
    RootCandidateSource,
    compile_root_item,
)
from app.domain.itemized.epoch.seal_binding import (
    AppliedSourceRevision,
    ContextSealPreparation,
)
from app.domain.itemized.epoch.source_protocol import (
    CURRENT_SOURCE_PROTOCOL_VERSION,
    SourceModelBlock,
    SourceReplacementIndex,
    parse_source_blocks,
    render_source_blocks,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import contribution_content_hash
from app.domain.itemized.identity.refs import selection_ref_identity
from app.domain.itemized.plans.contributions import (
    ContextContribution,
    ContributionResolver,
)
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.selection import (
    AdoptedSelection,
    explicit_entries,
)
from app.services.infrastructure.mcp.extension_catalog import MCP_GUIDANCE_SOURCE_ID
from app.services.infrastructure.mcp.tool_definitions import is_definition_resource_id
from app.services.infrastructure.rollout_context.assembly.seal_preflight import (
    canonical_tool_pairings,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    index_source_frames,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceSnapshot,
    PendingContextSourceBatch,
    full_source_id,
    source_delta_id,
)
from app.services.mapping.itemized.prefix_frames import project_canonical_prefix_frames


def _base_sources(batch: PendingContextSourceBatch) -> tuple[ContextSourceSnapshot, ...]:
    """Fork 需要独立重建 root 时，正文和贡献身份都取切点版本。"""
    inherited = {delta.source_id: delta.inherited_base for delta in batch.deltas if delta.inherited_base is not None}
    for source in batch.sources:
        if source.history:
            root = source.history[0]
            inherited[source.descriptor.source_id] = (root.contribution.source_revision, root.content)
    if not inherited:
        return batch.sources
    return tuple(
        replace(source, revision=base[0], content=base[1])
        if (base := inherited.get(source.descriptor.source_id)) is not None else source
        for source in batch.sources
    )


def source_contributions(
    batch: PendingContextSourceBatch, *, registered: Mapping[str, ContextContribution] | None = None,
) -> tuple[ContextContribution, ...]:
    """先登记完整来源，registry 分配唯一 source ordinal；delta 使用独立不可变身份。"""
    # 冻结批次已校验来源唯一且 delta 必有所属；仅有增量时建一次索引，避免逐条重扫。
    updates = {
        source.descriptor.source_id: source for source in batch.sources
    } if batch.deltas else {}
    # ContextContribution 校验摘要时已同时计算正文长度，producer 不再单独编码求长。
    contributions = []
    for source in _base_sources(batch):
        identity = full_source_id(source.descriptor.source_id, source.revision)
        if source.history:
            first = source.history[0].contribution
            if first.contribution_kind == "prompt" and first.contribution_id != identity:
                raise RuntimeError("source-cut-frontier-conflict: 来源基准身份不一致")
            contributions.extend(frame.contribution for frame in source.history)
            continue
        existing = registered.get(identity) if registered else None
        if (existing is not None and existing.source_kind == source.descriptor.source_kind
                and existing.root_placement == source.descriptor.root_placement
                and existing.source_binding is not None and existing.source_binding.source_ref == source.descriptor.source_id
                and existing.source_revision == source.revision and existing.body == source.content):
            contributions.append(existing)
            continue
        contributions.append(ContextContribution(
            contribution_id=identity,
            source_kind=source.descriptor.source_kind,
            source_revision=source.revision,
            body=source.content,
            content_hash=contribution_content_hash("prompt", source.content),
            source_binding=source.descriptor.binding(source.content),
            root_placement=source.descriptor.root_placement,
        ))
    for delta in batch.deltas:
        kind = "csm_protocol_update" if delta.source_kind == "csm_protocol" and delta.kind != "rebuild" else "notice"
        contributions.append(ContextContribution(
            contribution_id=source_delta_id(delta),
            source_kind=delta.source_kind,
            source_revision=delta.revision,
            contribution_kind=kind,
            body=delta.content,
            content_hash=contribution_content_hash(kind, delta.content),
            source_binding=updates[delta.source_id].descriptor.binding(updates[delta.source_id].content),
            root_placement=updates[delta.source_id].descriptor.root_placement,
        ))
    return tuple(contributions)


def _same_source_block(old: SourceModelBlock, current: SourceModelBlock) -> bool:
    # 两种操作都提供同一份完整有效状态；版本更新、替换关系和追踪仍须相同。
    return old == current or (
        old.representation == "full"
        and {old.operation, current.operation} == {"activate", "restore"}
        and replace(old, operation=current.operation) == current
    )


def _reuse_retained_prefix(
    frames: list[ProviderProfileItemFrame],
    retained_frames: tuple[ProviderProfileItemFrame, ...],
    retained_refs: frozenset[tuple[str, str]],
    new_source_start: int,
) -> tuple[list[ProviderProfileItemFrame], int, int]:
    """在封存顺序中复用仍有效的连续帧，直到首个变化的消息。"""
    if not frames or not retained_frames or frames[0].role != retained_frames[0].role:
        return frames, new_source_start, 0
    canonical = iter(index for index, frame in enumerate(frames) if frame.item_refs[0].ref_type == "canonical_item")
    sources = {
        frame.item_refs[0]: index for index, frame in enumerate(frames)
        if frame.role == "user" and frame.item_refs[0].ref_type == "source_item"
    }
    prefix: list[ProviderProfileItemFrame] = []
    used: set[int] = set()
    for ordinal, old in enumerate(retained_frames, start=1):
        if old.ordinal != ordinal:
            break
        if old.role == "system":
            if old.frame_bytes() != frames[0].frame_bytes():
                break
            used.add(0)
            prefix.append(frames[0])
            continue
        if old.item_refs[0].ref_type == "canonical_item":
            index = next(canonical, None)
            if index is None:
                break
            current = frames[index]
            if (current.item_refs, current.role, current.payload_kind, current.content) != (
                old.item_refs, old.role, old.payload_kind, old.content,
            ):
                break
            indices = [index]
        else:
            if any(
                (ref.ref_id, ref.source_revision) not in retained_refs for ref in old.item_refs
            ):
                break
            indices = []
            blocks = []
            members = ()
            while len(members) < len(old.item_refs):
                index = sources.get(old.item_refs[len(members)])
                if index is None or index in used or frames[index].source_protocol != old.source_protocol:
                    break
                indices.append(index)
                members += frames[index].item_refs
                if old.source_protocol is not None:
                    blocks.extend(parse_source_blocks(frames[index].content, expected_version=old.source_protocol))
            if members != old.item_refs:
                break
            if old.source_protocol is None:
                if len(indices) != 1 or frames[indices[0]].content != old.content:
                    break
            elif not all(
                _same_source_block(left, right)
                for left, right in zip(parse_source_blocks(old.content, expected_version=old.source_protocol), blocks, strict=True)
            ):
                break
        used.update(indices)
        prefix.append(old)
    remaining = [frame for index, frame in enumerate(frames) if index not in used]
    return (
        prefix + remaining,
        len(prefix) + sum(index not in used for index in range(new_source_start)),
        len(prefix),
    )


def compile_prefix_context(
    plan: ContextRequestPlan,
    items: Sequence[CanonicalItemRecord],
    batch: PendingContextSourceBatch,
    tool_set: ToolSetSnapshot,
    *,
    source_message_grouping: Literal["aggregate", "separate"] = "aggregate",
    overlay_bodies: Mapping[str, object],
    previous: ContextAssemblySnapshot | None,
    provider_profile: str,
    turn_id: str | None,
    initial_assembly: bool = False,
    transition: PendingPrefixEpochTransition | None = None,
    retained_source_assembly: ContextAssemblySnapshot | None = None,
    retained_source_refs: frozenset[tuple[str, str]] = frozenset(),
    rewind_source_refs: frozenset[tuple[str, str]] = frozenset(),
    retained_source_bodies: Mapping[str, object] | None = None,
    allow_provider_reprojection: bool = False,
    deselected_source_ids: frozenset[str] = frozenset(),
    history_gap: bool = False,
    append_after: ContextAssemblySnapshot | None = None,
) -> tuple[ContextRequestPlan, ContextSealPreparation]:
    """同 epoch 精确继承已封存 prefix，只在真实边界重编 root。"""
    tool_ref = plan.tool_set_refs[0]
    contribution_resolver = ContributionResolver(plan.contributions)
    compatibility_key = tool_set.compatibility_key(tool_ref)
    previous_binding = previous.seal_binding if previous is not None else None
    provider_reprojection = False
    if previous is not None and previous_binding is None:
        raise RuntimeError("context-seal-binding-required: applied assembly 缺少 epoch binding")
    if previous_binding is None or initial_assembly:
        state = initial_epoch_state(
            provider_profile=provider_profile, tool_compatibility_key=compatibility_key,
            turn_id=turn_id, transition=transition,
        )
    elif transition is not None or compatibility_key != previous_binding.prefix.state.tool_compatibility_key:
        state = open_rebuild_epoch(
            previous_binding.prefix.state,
            reason=transition.reason if transition is not None else EpochReason.TOOLSET_CHANGED,
            provider_profile=provider_profile, tool_compatibility_key=compatibility_key,
            transition=transition, turn_id=turn_id,
        )
    elif history_gap:
        state = open_rebuild_epoch(
            previous_binding.prefix.state, reason=EpochReason.HISTORY_GAP,
            provider_profile=provider_profile, tool_compatibility_key=compatibility_key, turn_id=turn_id,
        )
    elif (
        allow_provider_reprojection
        and provider_profile != previous_binding.prefix.state.provider_profile
    ):
        # 只有路由本次明确选中的候选可授权换投影；未授权的漂移仍由 append 拒绝。
        state = open_rebuild_epoch(
            previous_binding.prefix.state, reason=EpochReason.PROVIDER_CHANGED,
            provider_profile=provider_profile, tool_compatibility_key=compatibility_key,
            turn_id=turn_id,
        )
        provider_reprojection = True
    else:
        state = previous_binding.prefix.state
    rebuilding = not state.epoch_applied and not provider_reprojection
    source_rebuild = transition is not None and transition.reason in {EpochReason.REWIND, EpochReason.COMPACTION}
    rewind_binding = None
    if state.epoch.reason == EpochReason.REWIND and rebuilding and retained_source_assembly is not None:
        retained_binding = retained_source_assembly.seal_binding
        if (retained_binding is not None
                and retained_binding.prefix.state.provider_profile == provider_profile
                and retained_binding.prefix.state.tool_compatibility_key == compatibility_key):
            rewind_binding = retained_binding
    fork_binding = (
        previous_binding if initial_assembly and transition is None
        and previous_binding is not None and retained_source_assembly is previous
        and previous_binding.prefix.state.provider_profile == provider_profile
        and previous_binding.prefix.state.tool_compatibility_key == compatibility_key
        and (previous_binding.root is None or previous_binding.root.source_protocol is not None)
        else None
    )
    if rebuilding and not source_rebuild and previous_binding is not None and not initial_assembly:
        # ToolSet 重建不修改 source 状态；已封存的 untracked 用户来源仍属于
        # 当前 owner 的有效上下文。复用真实 selection/frame，不重新观察来源。
        retained_source_assembly = previous
        retained_source_refs = frozenset(
            (ref.ref_id, ref.source_revision)
            for frame in previous_binding.prefix.state.frames for ref in frame.item_refs
            if frame.role == "user" and ref.ref_type == "source_item"
            and ref.source_tracking_at_seal == "untracked"
        )
    local = plan.local_index
    if local is None and any(ref.ref_type == "canonical_item" and ref.thread_id != plan.thread_id for ref in plan.refs):
        raise ValueError("source-mismatch: stable prefix 不得跨 thread 拼接 canonical refs")
    # 同一执行已采用的顺序决定切点。来源每轮重新绑定，不能按 Item 数量推断其位置。
    prior = None
    if (local is not None and previous is not None and append_after is previous
            and previous_binding is not None and state is previous_binding.prefix.state
            and not rebuilding and not history_gap
            and isinstance(previous.selection, AdoptedSelection) and previous.selection.local_index is not None
            and all(ref.availability == "available" for _, ref in previous.selection.local_index.sources)
            and local.follows_input(previous.selection.local_index) and len(items) == len(local.canonical)):
        prior = previous.selection.local_index
    if prior is not None:
        start = len(prior.canonical)
        items = items[start:]
        candidates = (*plan.source_refs, *local.canonical[start:])
    else:
        candidates = plan.refs
    by_identity = {selection_ref_identity(ref): ref for ref in candidates}
    # prefix wire 的 local ID 只在当前 owner thread 内解析。
    by_contribution = {source.contribution_id: source for source in plan.contributions}
    selected_identities: list[tuple[str, ...]] = []
    root = previous_binding.root if previous_binding is not None else None
    if provider_reprojection:
        # 复用原封存的正文、角色、身份与顺序；不重新观察来源或重编 root。
        if root is not None:
            root = replace(root, epoch=state.epoch, provider_profile=provider_profile)
        retained_frames = []
        for frame in previous_binding.prefix.state.frames:
            refs = frame.item_refs
            if frame.role == "system" and root is not None:
                refs = (AppendedItemRef(
                    "source_item", f"root:{root.epoch.token}", "compiled-root", root.frame_hash(), "tracked",
                ),)
            retained_frames.append(replace(
                frame, ordinal=len(retained_frames) + 1, provider_profile=provider_profile, item_refs=refs,
            ))
        state = replace(state, frames=tuple(retained_frames))
    frames: list[ProviderProfileItemFrame] = []
    source_by_id = {source.descriptor.source_id: source for source in batch.sources}
    fork_sources: set[str] = set()
    if fork_binding is not None:
        old_root = fork_binding.root
        old_root_revisions = {ref.source_identity: ref.revision for ref in old_root.sources} if old_root is not None else {}
        old_blocks = {
            block.source_identity: block
            for block in (() if old_root is None else parse_source_blocks(
                old_root.content, expected_version=old_root.source_protocol,
            ))
        }
        histories = index_source_frames(fork_binding.prefix.state.frames, source_by_id.keys())
        deltas = {delta.source_id: delta for delta in batch.deltas}
        # 新 Thread 仍有自己的 epoch。只有目标 CSM 证实的基准才继承旧 root
        # 和 tail 链，当前观察的更新继续由已有 delta 路径提交。
        for identity, source in source_by_id.items():
            if (identity in deselected_source_ids or identity in RETIRED_INSTRUCTION_SOURCE_IDS
                    or is_definition_resource_id(identity) or not source.tracked):
                continue
            base = old_blocks.get(identity)
            history = histories.get(identity, ())
            if any((ref.ref_id, ref.source_revision) not in retained_source_refs for _, ref in history):
                continue
            if base is not None and (
                base.source_tracking_at_seal != "tracked"
                or (base.source_kind, base.name, base.root_placement) != (
                    source.descriptor.source_kind, source.descriptor.name, source.descriptor.root_placement,
                )
            ):
                continue
            if history:
                latest = history[-1][1]
                if latest.source_tracking_at_seal != "tracked":
                    continue
                revision = latest.source_revision
            elif base is not None:
                revision = old_root_revisions[identity]
            else:
                continue
            delta = deltas.get(identity)
            if ((source.revision == revision or (base is not None and not history and base.body == source.content)) and (
                delta is None or (delta.kind == "activation" and delta.previous_revision is None
                                  and delta.selection_sequence == 0)
            )) or (
                delta is not None and delta.kind == "delta"
                and (delta.inherited_base[0] if delta.inherited_base else delta.previous_revision) == revision
            ):
                fork_sources.add(identity)
    base_sources = _base_sources(batch) if rebuilding else ()
    if rebuilding:
        candidates: dict[str, tuple[RootCandidateSource, tuple[str, ...]]] = {}
        observed = (source_by_id.keys() - fork_sources) | deselected_source_ids | RETIRED_INSTRUCTION_SOURCE_IDS
        if retained_source_assembly is not None:
            retained_binding = retained_source_assembly.seal_binding
            if retained_binding is None:
                raise RuntimeError("checkpoint-context-state-conflict: retained source 缺少 immutable prefix")
            provenance = {
                (source.source_identity, source.revision): source
                for source in (() if retained_binding.root is None else retained_binding.root.sources)
            }
            retained_contributions = ContributionResolver(retained_source_assembly.contributions)
            for entry in explicit_entries(retained_source_assembly.selection):
                source = retained_contributions.resolve(entry.ref)
                if (not entry.included or source is None or source.source_binding is None
                        or source.contribution_kind != "prompt" or source.root_placement != "root_eligible"
                        or (entry.ref.ref_id, source.source_revision) not in retained_source_refs):
                    continue
                identity = source.source_binding.source_ref
                if identity in observed:
                    continue
                contribution = by_contribution[source.contribution_id]
                content = (retained_source_bodies or {}).get(contribution.contribution_id)
                prior_source = provenance.get((identity, source.source_revision))
                if (not isinstance(content, str) or contribution.source_ordinal is None
                        or (prior_source is not None and contribution.source_ordinal != prior_source.source_ordinal)):
                    raise RuntimeError("checkpoint-context-state-conflict: retained root detail/ordinal 不一致")
                if not content:
                    continue
                # 只提升已选中的完整 typed 来源；notice/delta 仍保留为 user。
                candidates[identity] = (RootCandidateSource(
                    source_identity=identity, source_kind=source.source_kind,
                    name=prior_source.name if prior_source is not None else identity,
                    revision=source.source_revision, content=content,
                    source_ordinal=contribution.source_ordinal, root_placement="root_eligible",
                    included_reason="initial" if state.epoch.reason == EpochReason.INITIAL else "epoch_rebuild",
                    source_tracking_at_seal="tracked" if identity in fork_sources else "untracked",
                ), ("request_only", entry.ref.ref_id, plan.thread_id))
        for source in base_sources:
            if (source.descriptor.source_id in deselected_source_ids
                    or source.descriptor.source_id in fork_sources
                    or (source.history and source.history[0].contribution.contribution_kind != "prompt")
                    or source.descriptor.root_placement != "root_eligible" or not source.content):
                continue
            contribution = by_contribution[full_source_id(source.descriptor.source_id, source.revision)]
            if contribution.source_ordinal is None:
                raise RuntimeError("root compiler 缺少 registry 分配的 source ordinal")
            candidates[source.descriptor.source_id] = (RootCandidateSource(
                source_identity=source.descriptor.source_id,
                source_kind=source.descriptor.source_kind,
                name=source.descriptor.name,
                revision=source.revision, content=source.content,
                source_ordinal=contribution.source_ordinal,
                root_placement=source.descriptor.root_placement,
                included_reason=(
                    "toolset_policy" if source.descriptor.policy_key is not None
                    else "initial" if state.epoch.reason == EpochReason.INITIAL else "epoch_rebuild"
                ),
                source_tracking_at_seal="tracked" if source.tracked else "untracked",
            ), ("request_only", contribution.contribution_id, plan.thread_id))
        selected_identities.extend(identity for _, identity in candidates.values())
        root = compile_root_item(state, [candidate for candidate, _ in candidates.values()])
        if root is not None:
            # 等价的完整 root 不因 epoch 原因变化而重编码。
            prior_root_binding = previous_binding if state.epoch.reason == EpochReason.COMPACTION else (rewind_binding or fork_binding)
            old_root = None if prior_root_binding is None else prior_root_binding.root
            if (old_root is not None and old_root.source_protocol is not None
                    and (old_root.source_protocol == root.source_protocol or fork_binding is not None)
                    and len(old_root.sources) == len(root.sources)):
                old_blocks = parse_source_blocks(old_root.content, expected_version=old_root.source_protocol)
                current_blocks = parse_source_blocks(root.content, expected_version=root.source_protocol)
                changed_codec = old_root.source_protocol != root.source_protocol
                if all(
                    _same_source_block(replace(old, revision=None) if changed_codec else old, current)
                    and (not changed_codec or historical.revision == selected.revision)
                    for old, current, historical, selected in zip(
                        old_blocks, current_blocks, old_root.sources, root.sources, strict=True,
                    )
                ):
                    root = replace(root, content=old_root.content, source_protocol=old_root.source_protocol)
            frames.append(ProviderProfileItemFrame(
                1, provider_profile, "system", "text", root.content,
                (AppendedItemRef(
                    "source_item", f"root:{root.epoch.token}", "compiled-root",
                    root.frame_hash(), "tracked",
                ),),
                source_protocol=root.source_protocol,
            ))
    elif previous is not None:
        if prior is not None:
            inherited_refs = (ref for _, ref in prior.sources)
        elif isinstance(previous.selection, AdoptedSelection):
            inherited_refs = (ref for ref in previous.refs if ref.availability == "available")
        else:
            inherited_refs = (entry.ref for entry in previous.selection if entry.included and entry.ref.ref_type != "tool_set")
        for ref in inherited_refs:
            identity = selection_ref_identity(ref)
            if identity not in by_identity:
                raise RuntimeError(
                    "stable-prefix-violation: canonical/source 消失而没有真实 rebuild boundary: "
                    + ref.ref_id
                )
            selected_identities.append(identity)
    rewind_sources: set[str] = set()
    if rewind_binding is not None:
        # 来源当前仍处于回退目标的版本时，完整保留其已选基准与后续增量。
        # 这样旧增量在回退点之前的原帧仍可参与逐字节前缀复用。
        owner_sources = {identity for identity, source in source_by_id.items()
                         if source.descriptor.replaces_retained_history}
        for identity, history in index_source_frames(rewind_binding.prefix.state.frames, owner_sources).items():
            source_refs = frozenset((ref.ref_id, ref.source_revision) for _, ref in history)
            if (history[-1][1].source_revision == source_by_id[identity].revision and source_refs <= rewind_source_refs
                    and history[-1][1].source_tracking_at_seal == (
                        "tracked" if source_by_id[identity].tracked else "untracked"
                    )):
                rewind_sources.add(identity)
                retained_source_refs |= source_refs
    delta_values: list[tuple[str, ContextSourceSnapshot, str, Literal["activate", "update", "replace", "restore"]]] = [
        (source_delta_id(delta), source_by_id[delta.source_id], delta.content,
         "update" if delta.kind == "delta" else "restore" if delta.kind == "rebuild"
         else "replace" if delta.previous_revision is not None else "activate")
        for delta in batch.deltas if not rebuilding or (
            delta.kind == "delta" and (delta.source_id in fork_sources or delta.inherited_base is not None)
        )
    ]
    tail_values = (
        [
            (full_source_id(source.descriptor.source_id, source.revision), source, source.content,
             "activate" if source.applied_revision is None else "restore")
            for source in base_sources
            if source.descriptor.source_id not in deselected_source_ids
            and source.descriptor.source_id not in rewind_sources
            and source.descriptor.source_id not in fork_sources
            and not source.history and (source.descriptor.root_placement == "tail_only" or not source.content)
        ] + delta_values if rebuilding else delta_values
    )
    # 旧正文缺口只影响该来源的差分。原请求已有接收证明时，保留前缀并追加说明。
    if not rebuilding:
        tail_values.extend(
            (full_source_id(source.descriptor.source_id, source.revision), source, source.content, "activate")
            for source in batch.sources if source.descriptor.source_kind == "source_gap"
        )
    current_tail = {(source.descriptor.source_id, source.revision): content
                    for _, source, content, _ in tail_values
                    if source.descriptor.source_id not in fork_sources} if rebuilding else {}
    replacements = SourceReplacementIndex()

    def append_source(
        ref_id: str, source: ContextSourceSnapshot, content: str,
        operation: Literal["activate", "update", "replace", "restore"],
    ) -> ProviderProfileItemFrame:
        protocol = CURRENT_SOURCE_PROTOCOL_VERSION
        if by_contribution[ref_id].contribution_kind == "csm_protocol_update":
            protocol = None
        block = SourceModelBlock(
            source_identity=source.descriptor.source_id, name=source.descriptor.name,
            source_kind=source.descriptor.source_kind, operation=operation,
            representation="unified_diff" if (
                operation == "update" and source.revision != source.descriptor.inactive_revision
                and content != source.content
                and source.descriptor.render_update is None
            ) else "full",
            source_tracking_at_seal="tracked" if source.tracked else "untracked",
            root_placement=source.descriptor.root_placement, body=content,
        )
        replaced = replacements.replacements_for(block)
        if replaced:
            block = replace(block, operation="replace")
        block = replace(block, replaces=replaced)
        replacements.record(block)
        frame = ProviderProfileItemFrame(
            len(state.frames) + len(frames) + 1, provider_profile, "user", "text",
            content if protocol is None else render_source_blocks((block,)),
            (AppendedItemRef(
                "source_item", ref_id, source.descriptor.source_id, source.revision,
                "tracked" if source.tracked else "untracked",
            ),),
            source_protocol=protocol,
        )
        selected_identities.append(("request_only", ref_id, plan.thread_id))
        frames.append(frame)
        return frame

    # 完整扩展指引在新前缀中先于摘要，独立成 user 帧而不提升为系统指令。
    # 每个新前缀都从完整基准开始；相同定义不因 activate/restore 不同而丢失缓存。
    guidance = next(
        (value for value in tail_values if value[1].descriptor.source_id == MCP_GUIDANCE_SOURCE_ID and value[2]),
        None,
    ) if rebuilding and state.epoch.reason != EpochReason.REWIND else None
    guidance_frame = append_source(*guidance[:3], "activate") if guidance is not None else None

    inherited = set(selected_identities)
    canonical_items = [
        item for item in items
        if ("canonical_item", item.item_id, plan.thread_id) in by_identity
        and ("canonical_item", item.item_id, plan.thread_id) not in inherited
    ]
    canonical_frames, canonical_ids = project_canonical_prefix_frames(
        canonical_items, provider_profile=provider_profile,
        start_ordinal=len(state.frames) + len(frames),
    )
    receipts = {
        source.body["call_item_id"]: source for source in plan.contributions
        if source.is_tool_receipt and source.body is not None
        and ("request_only", source.contribution_id, plan.thread_id) not in inherited
    }
    if receipts or history_gap or sum(frame.role == "tool" for frame in canonical_frames) > 1:
        # 审批拒绝可能早于同批工具的真实结果，补回执也可能晚于新输入。
        # 只按本次新增帧的原配对关系恢复声明顺序，不重排已封存的前缀。
        paired = {
            call[1]: result for call, result in canonical_tool_pairings(
                {("canonical_item", item.item_id, plan.thread_id): item for item in canonical_items
                 if item.semantic_kind in {"tool_call", "tool_result"}},
                tool_receipts={key: source.contribution_id for key, source in receipts.items()},
            )
        }
        replies = {frame.item_refs[0].ref_id: frame for frame in canonical_frames if frame.role == "tool"}
        selected: dict[tuple[str, ...], None] = {}
        for frame in canonical_frames:
            if frame.role == "tool" and frame.item_refs[0].ref_id not in replies:
                continue
            item_ids = frame.content["item_ids"]
            frames.append(replace(frame, ordinal=len(state.frames) + len(frames) + 1))
            selected.update(dict.fromkeys(("canonical_item", key, plan.thread_id) for key in item_ids))
            if frame.role != "assistant":
                continue
            declarations = [key for key in item_ids if key in paired]
            for key in declarations:
                ordinal = len(state.frames) + len(frames) + 1
                if (source := receipts.get(key)) is not None:
                    frames.append(ProviderProfileItemFrame(
                        ordinal, provider_profile, "tool", "structured_content", source.body,
                        (AppendedItemRef(source.contribution_kind, source.contribution_id),),
                    ))
                else:
                    reply = replies.pop(paired[key][1], None)
                    if reply is None:
                        raise ValueError("source-mismatch: 工具组缺少同一调用的结果")
                    frames.append(replace(reply, ordinal=ordinal))
                selected[paired[key]] = None
        selected_identities.extend(selected)
    else:
        frames.extend(canonical_frames)
        selected_identities.extend(("canonical_item", item_id, plan.thread_id) for item_id in canonical_ids)
    restored = False
    if rebuilding and any(source.history for source in batch.sources):
        # 实际采用晚于首轮的来源仍是独立更新，按原序归位，缺失或倒序的锚点都不能复用。
        # 不同来源在同一前缀交错出现，依照原请求选集顺序归位。
        updates = iter(sorted(
            ((source, old) for source in batch.sources for old in source.history
             if old.contribution.contribution_kind == "notice"),
            key=lambda entry: entry[1].ordinal,
        ))
        pending_update = next(updates, None)
        if pending_update is not None:
            original_frames, frames = frames, []
            for frame in original_frames:
                frames.append(replace(frame, ordinal=len(frames) + 1))
                if frame.item_refs[0].ref_type != "canonical_item":
                    continue
                while pending_update is not None and pending_update[1].after_item_id == frame.content["item_ids"][-1]:
                    source, old = pending_update
                    contribution = old.contribution
                    historical = replace(source, revision=contribution.source_revision, content=old.content, history=())
                    append_source(contribution.contribution_id, historical, contribution.body, old.operation)
                    pending_update = next(updates, None)
            if pending_update is not None:
                raise RuntimeError("source-cut-frontier-conflict: 来源更新缺少有序输入锚点")
            restored = True
    ordinal = len(state.frames) + len(frames)
    if rebuilding and retained_source_assembly is not None:
        root_revisions = {source.source_identity: source.revision for source in (() if root is None else root.sources)}
        materialized = set(root_revisions) & set(source_by_id)
        materialized.update(source.descriptor.source_id for _, source, _, _ in tail_values
                            if source.descriptor.replaces_retained_history)
        materialized -= fork_sources
        retained_frames = retained_source_assembly.seal_binding.prefix.state.frames
        # 旧 root 只物化自身版本，晚于该版本的历史 delta 仍构成有效状态；
        # owner 本次提供的完整版本才覆盖此前全部更新，不能按 source ID 一刀切。
        # 单次遍历冻结前缀定位各 root 的精确版本，不为每个来源重复扫描全部历史帧。
        root_cutoffs = {identity: 0 for identity in root_revisions if identity not in materialized | fork_sources}
        for frame in retained_frames if root_cutoffs else ():
            for ref in frame.item_refs:
                identity = ref.source_identity
                if identity in root_cutoffs and ref.source_revision == root_revisions[identity]:
                    root_cutoffs[identity] = max(root_cutoffs[identity], frame.ordinal)
        # 新 epoch 只携带每个 Skill 最后一次完整选择及其后续 diff；
        # A→B→A 的旧 A 帧仍留在历史 assembly，不在新上下文中形成重影。
        skill_cutoffs = {
            block.source_identity: frame.ordinal
            for frame in retained_frames if frame.role == "user" and frame.source_protocol is not None
            for ref, block in zip(frame.item_refs, parse_source_blocks(
                frame.content, expected_version=frame.source_protocol,
            ), strict=True)
            if block.source_kind == "skill" and block.representation == "full"
            and (ref.ref_id, ref.source_revision) in retained_source_refs
        }
        # 回退和分支按原消息位置重投影。聚合帧仅保留部分成员、或 root
        # 发生变化时，不能靠整帧前缀命中来维持它与后续回答的顺序。
        restore_order = state.epoch.reason == EpochReason.REWIND or initial_assembly
        positions = {
            (ref.ref_type, ref.ref_id): index
            for index, current in enumerate(frames, start=1) for ref in current.item_refs
            if current.role != "system"
        } if restore_order else {}
        insertions: dict[int, list[ProviderProfileItemFrame]] = {}
        position: int | None = int(root is not None)
        for frame in retained_frames:
            if frame.role != "user" or frame.item_refs[0].ref_type != "source_item":
                if restore_order and frame.role != "system":
                    anchor = frame.item_refs[0]
                    position = positions.get((anchor.ref_type, anchor.ref_id))
                continue
            blocks = parse_source_blocks(frame.content, expected_version=frame.source_protocol) if frame.source_protocol is not None else ()
            kept_refs, kept_blocks = [], []
            for index, ref in enumerate(frame.item_refs):
                identity = ref.source_identity
                if (is_definition_resource_id(identity)
                        or identity in deselected_source_ids
                        or identity in RETIRED_INSTRUCTION_SOURCE_IDS
                        or identity in skill_cutoffs and frame.ordinal < skill_cutoffs[identity]
                        or identity in materialized
                        or identity in root_cutoffs and frame.ordinal <= root_cutoffs[identity]):
                    continue
                ref_identity = ("request_only", ref.ref_id, plan.thread_id)
                if ((ref.ref_id, ref.source_revision) not in retained_source_refs or ref_identity in inherited):
                    continue
                if ref_identity not in by_identity:
                    raise RuntimeError("checkpoint-context-state-conflict: retained source ref 已丢失")
                source = contribution_resolver.resolve(by_identity[ref_identity])
                revision_identity = (ref.source_identity, ref.source_revision)
                if source is not None and source.contribution_kind == "prompt" and revision_identity in current_tail:
                    retained_body = blocks[index].body if blocks else frame.content
                    if retained_body != current_tail[revision_identity]:
                        raise RuntimeError("source-identity-conflict: 同一 tail source revision 的完整正文不一致")
                    continue
                selected_identities.append(ref_identity)
                # 已由当前 CSM 确认且保留完整链的来源，不降格为历史快照。
                tracking = ref.source_tracking_at_seal if identity in rewind_sources or identity in fork_sources else "untracked"
                kept_refs.append(replace(ref, source_tracking_at_seal=tracking))
                if blocks:
                    kept_blocks.append(replace(blocks[index], source_tracking_at_seal=tracking))
            if kept_refs:
                if blocks:
                    assert frame.source_protocol is not None
                ordinal += 1
                retained = replace(
                    frame, ordinal=ordinal, provider_profile=provider_profile,
                    content=render_source_blocks(tuple(kept_blocks), version=frame.source_protocol) if frame.source_protocol is not None else frame.content,
                    item_refs=tuple(kept_refs),
                )
                if restore_order:
                    if position is None:
                        raise RuntimeError("source-cut-frontier-conflict: 保留来源缺少原消息锚点")
                    insertions.setdefault(position, []).append(retained)
                else:
                    frames.append(retained)
            if restore_order:
                for ref in frame.item_refs:
                    position = positions.get((ref.ref_type, ref.ref_id), position)
        if insertions:
            original_frames, frames = frames, list(insertions.get(0, ()))
            for index, current in enumerate(original_frames, start=1):
                frames.append(current)
                frames.extend(insertions.get(index, ()))
            restored = True
    if any(value[1].descriptor.source_kind == "skill" and value[3] != "update" for value in tail_values):
        for frame in (*state.frames, *frames):
            if frame.source_protocol is not None and frame is not guidance_frame:
                for block in parse_source_blocks(frame.content, expected_version=frame.source_protocol):
                    replacements.record(block)
    protocol_update = next((value for value in tail_values
                            if by_contribution[value[0]].contribution_kind == "csm_protocol_update"), None)
    if protocol_update is not None:
        append_source(*protocol_update)
    new_source_start = len(frames)
    for value in tail_values:
        if value is not guidance and value is not protocol_update:
            append_source(*value)
    # 持久 overlay 是独立的 post-user 来源；沿已有 typed ref 的 base/delta 顺序追加。
    inherited = set(selected_identities)
    ordinal = len(state.frames) + len(frames)
    for ref in plan.source_refs:
        identity = selection_ref_identity(ref)
        if ref.base_delta_role not in {"base", "delta"} or identity in inherited:
            continue
        selected_identities.append(identity)
        if ref.availability != "available":
            continue
        contribution = contribution_resolver.resolve(ref)
        if (contribution is None or contribution.source_binding is None
                or contribution.source_binding.source_ref is None or contribution.source_binding.overlay_id is None):
            raise ValueError("source-mismatch: active overlay 缺少唯一 source binding")
        ordinal += 1
        frames.append(ProviderProfileItemFrame(
            ordinal, provider_profile, "user", "text",
            render_source_blocks((SourceModelBlock(
                source_identity=contribution.source_binding.source_ref,
                name=contribution.source_binding.overlay_id,
                source_kind=contribution.source_kind,
                operation="activate" if ref.base_delta_role == "base" else "update",
                representation="full", source_tracking_at_seal="tracked",
                root_placement=contribution.root_placement, body=overlay_bodies[ref.ref_id],
            ),)),
            (AppendedItemRef(
                "source_item", ref.ref_id, contribution.source_binding.source_ref,
                contribution.source_revision, "tracked",
            ),),
            source_protocol=CURRENT_SOURCE_PROTOCOL_VERSION,
        ))
    # 仅合并本次新增的来源；继承或携带的封存 frame 保持自己的消息边界。
    if source_message_grouping not in {"aggregate", "separate"}:
        raise ValueError("context.source_messages.grouping 必须是 aggregate 或 separate")
    reuse_binding = rewind_binding or fork_binding
    reused_count = 0
    if reuse_binding is not None:
        frames, new_source_start, reused_count = _reuse_retained_prefix(
            frames, reuse_binding.prefix.state.frames,
            rewind_source_refs if rewind_binding is not None else retained_source_refs, new_source_start,
        )
    if restored or reused_count:
        frames = [
            frame if frame.ordinal == ordinal else replace(frame, ordinal=ordinal)
            for ordinal, frame in enumerate(frames, start=1)
        ]
        # 复用的 assistant frame 可同时承载思考和工具调用，不能只把首个 Item 排在结果前。
        wire_identities = list(dict.fromkeys(
            ("canonical_item" if ref.ref_type == "canonical_item" else "request_only", ref_id, plan.thread_id)
            for frame in frames[:new_source_start if restored else reused_count] if frame.role != "system"
            for ref in frame.item_refs
            for ref_id in (frame.content["item_ids"] if ref.ref_type == "canonical_item" else (ref.ref_id,))
        ))
        ranked = set(wire_identities)
        root_count = len(root.sources) if root is not None else 0
        selected_identities[root_count:] = wire_identities + [
            identity for identity in selected_identities[root_count:] if identity not in ranked
        ]
    new_sources = frames[new_source_start:]
    if source_message_grouping == "aggregate" and len(new_sources) > 1:
        grouped = replace(
            new_sources[0],
            content=render_source_blocks(tuple(
                block for frame in new_sources
                for block in parse_source_blocks(frame.content, expected_version=frame.source_protocol)
            )),
            item_refs=tuple(ref for frame in new_sources for ref in frame.item_refs),
        )
        frames[new_source_start:] = [grouped]
    state = append_items(
        state, frames, desired_provider_profile=provider_profile,
        desired_tool_compatibility_key=compatibility_key,
    )
    selected_refs = tuple(by_identity[identity] for identity in selected_identities)
    index = local.select(selected_refs, prior) if local is not None else None
    if index is not None:
        selected_refs = index.refs
    selected_contribution_ids = {
        contribution.contribution_id
        for ref in (selected_refs if index is None else (source for _, source in index.sources))
        if (contribution := contribution_resolver.resolve(ref)) is not None
    }
    selected_plan = plan.with_same_tool_snapshot(
        refs=selected_refs, selection=(), local_index=index,
        # sealed 预算 preview 的 ordinal 由同次 composer 绑定；最终 projector
        # 会统一筛选并重新绑定，编译阶段不切碎这份不可变 assembly manifest。
        contributions=plan.contributions if plan.plan_state == "sealed" else tuple(
            source for source in plan.contributions
            if source.contribution_id in selected_contribution_ids
        ),
    )
    preparation = ContextSealPreparation(
        prefix_state=state, root=root, tool_set=tool_set,
        previous_assembly_id=previous.assembly_id if previous is not None else None,
        source_revisions=(
            # tracked rebuild 提交冻结 control CAS；activation 来源只在
            # revision 真正变化时推进 applied，完整帧已由新 epoch 独立封存。
            tuple(AppliedSourceRevision(
                source.descriptor.source_id, source.revision,
                f"source-rebuild:{transition.transition_id}:{source.descriptor.source_id}:{source.selection_sequence}",
                source.applied_revision,
                expected_control_revision=source.expected_control_revision,
            ) for source in batch.sources if (
                source.expected_control_revision is not None
                or source.revision != source.applied_revision
                or any(delta.source_id == source.descriptor.source_id for delta in batch.deltas)
            ))
            if source_rebuild else tuple(AppliedSourceRevision(
                delta.source_id, delta.revision,
                source_delta_id(delta),
                delta.previous_revision,
                expected_control_revision=delta.control_revision or None,
            ) for delta in batch.deltas)
        ),
        transition=transition,
    )
    return selected_plan, preparation
