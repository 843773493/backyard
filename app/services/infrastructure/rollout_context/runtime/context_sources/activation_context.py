"""冻结资源的正文沿正常 CSM 观察和封存路径采用。"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceRebuildState,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)

ReadActivationPayload = Callable[[ResourceActivationSnapshotRef, ResourceProvenanceRef], object]
_ABSENT_SOURCE = ("", sha256_jcs({"content": ""}))


def sealed_resource_source_ids(snapshot: ContextAssemblySnapshot, kinds: frozenset[str]) -> frozenset[str]:
    """用封存的来源引用识别仍有效的资源，历史中的撤回前正文继续保留。"""
    ids = {source.source_binding.source_ref for source in snapshot.contributions
           if source.source_kind in kinds and source.source_binding is not None}
    seal = snapshot.seal_binding
    if not ids or seal is None:
        return frozenset()
    revisions = {source.source_identity: source.revision for source in seal.root.sources
                 if source.source_identity in ids} if seal.root is not None else {}
    revisions.update((ref.source_identity, ref.source_revision) for frame in seal.prefix.state.frames
                     for ref in frame.item_refs if ref.source_identity in ids)
    return frozenset(source for source, revision in revisions.items()
                     if source is not None and revision not in {None, _ABSENT_SOURCE[1]})


@dataclass(frozen=True, slots=True)
class FrozenResourceContextSource:
    descriptor: ContextSourceDescriptor
    read_content: Callable[[object], str]

    def read(
        self, activation: ResourceActivationSnapshotRef, read_payload: ReadActivationPayload,
    ) -> tuple[str, str]:
        for binding in activation.bindings:
            if binding.resource_id == self.descriptor.internal_locator:
                return self.read_content(read_payload(activation, binding)), binding.revision
        return _ABSENT_SOURCE


@dataclass(frozen=True, slots=True)
class FrozenResourceContextFamily:
    """一个贡献发布的多个冻结来源，资源 ID 同时是 CSM 来源 ID。"""

    source_kind: str
    describe: Callable[[str], ContextSourceDescriptor]
    read_content: Callable[[object], str]

    def select(
        self, activation: ResourceActivationSnapshotRef, known_source_ids: tuple[str, ...],
        visible_resource_ids: frozenset[str], read_payload: ReadActivationPayload,
    ) -> tuple[tuple[FrozenResourceContextSource, tuple[str, str]], ...]:
        active = {binding.resource_id: binding for binding in activation.bindings
                  if binding.resource_kind == self.source_kind and binding.resource_id in visible_resource_ids}
        result = []
        for source_id in sorted(active.keys() | set(known_source_ids)):
            source = FrozenResourceContextSource(self.describe(source_id), self.read_content)
            binding = active.get(source_id)
            frozen = _ABSENT_SOURCE if binding is None else (
                self.read_content(read_payload(activation, binding)), binding.revision,
            )
            result.append((source, frozen))
        return tuple(result)


def install_frozen_resource_sources(
    manager: ContextSourceManager,
    sources: tuple[tuple[FrozenResourceContextSource, tuple[str, str]], ...],
    read_payload: ReadActivationPayload,
    read_committed_source: Callable[[Callable[[ResourceActivationSnapshotRef], str]], str | None],
    *,
    rebuild: ContextSourceRebuildState | None,
) -> None:
    active = tuple((source, content, revision) for source, (content, revision) in sources
                   if content or manager.has_source(source.descriptor.source_id))
    if not active:
        return
    manager.register(*(source.descriptor for source, _, _ in active), tracking_status="tracked", rebuild=rebuild)

    def read_committed_content(
        source: FrozenResourceContextSource, content: str, revision: str, applied_revision: str,
    ) -> str | None:
        if revision == applied_revision:
            return content

        def read_prior(frozen: ResourceActivationSnapshotRef) -> str:
            prior, prior_revision = source.read(frozen, read_payload)
            if prior_revision != applied_revision:
                raise RuntimeError("resource-activation-snapshot-conflict: 已采用版本与封存资源不一致: "
                                   + source.descriptor.source_id)
            return prior

        return read_committed_source(read_prior)

    for source, content, revision in active:
        source_id = source.descriptor.source_id
        manager.restore_committed_baseline(source_id, partial(read_committed_content, source, content, revision))
        manager.observe(source_id, content, revision=revision, rebuild=rebuild).require_tracked()
