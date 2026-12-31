"""按选定历史的采用位置恢复冻结的根来源及其有序变更。"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from app.domain.itemized.hashing import contribution_content_hash
from app.domain.itemized.plans.contributions import ContextContribution, SourceBinding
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


def recover_source_history(
    descriptor: ContextSourceDescriptor, versions: tuple[tuple[AppliedSourceVersion, object], ...],
    *, promote_first: bool = False,
) -> tuple[HistoricalSourceFrame, ...]:
    """资源正文按原版本读取，重建的每段模型输入由原贡献哈希验证。"""
    frames: list[HistoricalSourceFrame] = []
    for version, payload in versions:
        if version.root_placement != descriptor.root_placement or version.kind not in {"notice", "prompt"}:
            raise RuntimeError("source-cut-frontier-conflict: 冻结历史来源角色不一致")
        if not callable(descriptor.read_frozen):
            raise TypeError(f"source-cut-frontier-conflict: 来源不支持切点恢复 {descriptor.source_id}")
        content = descriptor.read_frozen(payload)
        if promote_first and not frames:
            if descriptor.root_placement != "root_eligible" or not content:
                raise RuntimeError("source-cut-frontier-conflict: 无法提升摘要所需的来源基准")
            version = version._replace(
                contribution_id=full_source_id(descriptor.source_id, version.revision), kind="prompt",
                content_hash=contribution_content_hash("prompt", content),
            )
        if version.kind == "prompt" and frames:
            raise RuntimeError("source-cut-frontier-conflict: 冻结历史缺少唯一完整基准")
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
            content_hash=version.content_hash, source_binding=SourceBinding(
                source_ref=descriptor.source_id, rendered_revision=version.rendered_revision,
            ),
            root_placement=descriptor.root_placement,
        )
        frames.append(HistoricalSourceFrame(contribution, version.after_item_id, content, operation, version.ordinal))
    return tuple(frames)


def reconcile_source_cut(
    batch: PendingContextSourceBatch, history: tuple[HistoricalSourceFrame, ...], transition_id: str,
) -> PendingContextSourceBatch:
    """控制回执仍以原 CAS 为准，模型只需看切点到当前的净变化。"""
    binding = history[-1].contribution.source_binding
    assert binding and binding.source_ref
    source_id = binding.source_ref
    source = next(s for s in batch.sources if s.descriptor.source_id == source_id)
    baseline = history[-1]
    deltas = [d for d in batch.deltas if d.source_id != source_id]
    if source.content != baseline.content:
        revision = baseline.contribution.source_revision
        _, body = render_source_change(source.descriptor, source.revision, source.content, revision, baseline.content)
        existing = next((d for d in batch.deltas if d.source_id == source_id
                         and d.kind == "delta" and d.content == body and d.previous_revision == revision), None)
        deltas.append(replace(existing, inherited_base=(revision, baseline.content)) if existing else ContextSourceDelta(
            source_id=source_id, source_name=source.descriptor.name,
            source_kind=source.descriptor.source_kind, revision=source.revision,
            previous_revision=source.applied_revision, content=body, content_hash=source_content_hash(body),
            kind="delta", update_key=transition_id, inherited_base=(revision, baseline.content),
        ))
    return replace(batch, deltas=tuple(deltas), sources=tuple(
        replace(item, history=history) if item is source else item for item in batch.sources
    ))
